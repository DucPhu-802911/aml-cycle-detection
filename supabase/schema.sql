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
--   - Every function is owned by the non-login role aml_owner, with search_path = pg_catalog, pg_temp
--     (pg_temp last; every object is schema-qualified).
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
  from_account          text not null check (length(btrim(from_account)) between 1 and 128),
  to_account            text not null check (length(btrim(to_account)) between 1 and 128),
  amount                numeric(24, 4) not null check (amount > 0 and amount <> 'NaN'),
  currency              text not null check (currency ~ '^[A-Z]{3}$'),
  amount_received       numeric(24, 4) check (amount_received is null or (amount_received > 0 and amount_received <> 'NaN')),
  currency_received     text check (currency_received is null or currency_received ~ '^[A-Z]{3}$'),
  payment_format        text,
  counterparty_name     text,
  counterparty_country  text check (counterparty_country is null or counterparty_country ~ '^[A-Z]{2}$'),
  batch_id              uuid not null references public.ingest_batches(id),
  received_at           timestamptz not null default now(),
  unique (tenant_id, external_id),
  check ((amount_received is null) = (currency_received is null)),
  check (ts <= received_at),
  check (isfinite(ts))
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
  -- The point in time of the alert's knowledge: every transaction it used happened and was received by
  -- then (enforced in aml_upsert_alerts); never after created_at.
  as_of            timestamptz not null,
  status           text not null default 'open' check (status in ('open', 'in_case', 'closed')),
  created_at       timestamptz not null default now(),
  unique (tenant_id, dedupe_key),
  check (as_of <= created_at),
  check (isfinite(as_of))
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
  check (decided_by is null or (proposed_by is not null and decided_by <> proposed_by))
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

-- Which list versions screened each batch: traceable even when a batch produced no sanctions alert.
create table if not exists public.batch_screenings (
  batch_id         uuid not null references public.ingest_batches(id),
  tenant_id        uuid not null references public.tenants(id),
  list_version_id  uuid not null references public.sanctions_list_versions(id),
  names_screened   integer not null check (names_screened >= 0),
  hits             integer not null check (hits >= 0),
  screened_at      timestamptz not null default now(),
  primary key (batch_id, list_version_id)
);

-- -----------------------------------------------------------------------------
-- 2. Append-only case events
-- -----------------------------------------------------------------------------
create or replace function public.aml_reject_mutation()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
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
set search_path = pg_catalog, pg_temp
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
set search_path = pg_catalog, pg_temp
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
set search_path = pg_catalog, pg_temp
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
set search_path = pg_catalog, pg_temp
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
set search_path = pg_catalog, pg_temp
as $$
declare
  v_existing public.ingest_batches%rowtype;
  v_batch_id uuid := gen_random_uuid();
  v_row jsonb;
  v_ext text;
  v_dup text;
  v_old public.transactions%rowtype;
  v_inserted text[] := '{}';
  v_duplicates text[] := '{}';
  v_conflicts text[] := '{}';
  v_result jsonb;
  v_n integer;
  -- canonical values of the current row (validated before any comparison or insert)
  v_ts timestamptz;
  v_from text;
  v_to text;
  v_amount numeric;
  v_currency text;
  v_amount_r numeric;
  v_currency_r text;
  v_format text;
  v_cp_name text;
  v_cp_country text;
begin
  if p_tenant_id is null or p_idempotency_key is null then
    raise exception '[AML_VALIDATION] tenant and idempotency key are required' using errcode = '22023';
  end if;
  if not exists (select 1 from public.tenants where id = p_tenant_id and disabled_at is null) then
    raise exception '[AML_FORBIDDEN] Unknown or disabled tenant' using errcode = '42501';
  end if;
  if p_source is null or p_source not in ('api', 'csv') then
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
  if exists (select 1 from jsonb_array_elements(p_rows) r where jsonb_typeof(r) <> 'object') then
    raise exception '[AML_VALIDATION] every row must be an object' using errcode = '22023';
  end if;
  -- One set-based check for repeated external ids (not a per-row scan of an array).
  select btrim(r->>'external_id') into v_dup
  from jsonb_array_elements(p_rows) r
  group by btrim(r->>'external_id') having count(*) > 1 limit 1;
  if v_dup is not null then
    raise exception '[AML_VALIDATION] external_id % appears twice in the batch', v_dup using errcode = '22023';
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

  -- The tenant may have been disabled while this call waited for the lock: check again and hold it.
  perform 1 from public.tenants where id = p_tenant_id and disabled_at is null for share;
  if not found then
    raise exception '[AML_FORBIDDEN] Unknown or disabled tenant' using errcode = '42501';
  end if;

  for v_row in select value from jsonb_array_elements(p_rows) loop
    -- Text fields must be JSON strings (or null when optional), amounts strings or numbers: an object or
    -- array would otherwise be stored as its JSON text.
    if exists (select 1 from jsonb_each(v_row) e
               where (e.key in ('external_id', 'ts', 'from_account', 'to_account', 'currency', 'currency_received',
                                'payment_format', 'counterparty_name', 'counterparty_country')
                      and jsonb_typeof(e.value) not in ('string', 'null'))
                  or (e.key in ('amount', 'amount_received') and jsonb_typeof(e.value) not in ('string', 'number', 'null'))) then
      raise exception '[AML_VALIDATION] row %: a field has the wrong JSON type', coalesce(v_row->>'external_id', '?')
        using errcode = '22023';
    end if;
    v_ext := btrim(coalesce(v_row->>'external_id', ''));
    if v_ext = '' or length(v_ext) > 128 then
      raise exception '[AML_VALIDATION] external_id is required (1 to 128 characters)' using errcode = '22023';
    end if;

    -- Validate and canonicalise every field first: a known external id is compared on these values.
    begin
      v_ts := (v_row->>'ts')::timestamptz;
      v_from := btrim(v_row->>'from_account');
      v_to := btrim(v_row->>'to_account');
      v_amount := (v_row->>'amount')::numeric;
      v_currency := v_row->>'currency';
      v_amount_r := nullif(v_row->>'amount_received', '')::numeric;
      v_currency_r := nullif(v_row->>'currency_received', '');
      v_format := nullif(btrim(v_row->>'payment_format'), '');
      v_cp_name := nullif(btrim(v_row->>'counterparty_name'), '');
      v_cp_country := nullif(v_row->>'counterparty_country', '');
    exception when others then
      raise exception '[AML_VALIDATION] row %: %', v_ext, sqlerrm using errcode = '22023';
    end;
    if v_ts is null or not isfinite(v_ts) or v_ts > now() then
      raise exception '[AML_VALIDATION] row %: ts is missing or in the future', v_ext using errcode = '22023';
    end if;
    if coalesce(length(v_from), 0) not between 1 and 128 or coalesce(length(v_to), 0) not between 1 and 128 then
      raise exception '[AML_VALIDATION] row %: from_account and to_account are required', v_ext using errcode = '22023';
    end if;
    if v_amount is null or v_amount = 'NaN' or v_amount <= 0 or v_amount >= 1e20 or v_amount <> round(v_amount, 4) then
      raise exception '[AML_VALIDATION] row %: amount must be a positive number below 1e20 with at most 4 decimals', v_ext
        using errcode = '22023';
    end if;
    if v_currency is null or v_currency !~ '^[A-Z]{3}$' then
      raise exception '[AML_VALIDATION] row %: currency must be an ISO 4217 code', v_ext using errcode = '22023';
    end if;
    if (v_amount_r is null) <> (v_currency_r is null)
       or (v_amount_r is not null and (v_amount_r = 'NaN' or v_amount_r <= 0 or v_amount_r >= 1e20 or v_amount_r <> round(v_amount_r, 4)
                                       or v_currency_r !~ '^[A-Z]{3}$')) then
      raise exception '[AML_VALIDATION] row %: amount_received and currency_received go together and must be valid', v_ext
        using errcode = '22023';
    end if;
    if v_cp_country is not null and v_cp_country !~ '^[A-Z]{2}$' then
      raise exception '[AML_VALIDATION] row %: counterparty_country must be an ISO 3166 alpha-2 code', v_ext
        using errcode = '22023';
    end if;

    select * into v_old from public.transactions where tenant_id = p_tenant_id and external_id = v_ext;
    if found then
      -- Same external id again: identical content (every stored field) is a harmless duplicate;
      -- anything else is a reported conflict that never overwrites the stored transaction.
      if v_old.ts = v_ts and v_old.from_account = v_from and v_old.to_account = v_to
         and v_old.amount = v_amount and v_old.currency = v_currency
         and v_old.amount_received is not distinct from v_amount_r
         and v_old.currency_received is not distinct from v_currency_r
         and v_old.payment_format is not distinct from v_format
         and v_old.counterparty_name is not distinct from v_cp_name
         and v_old.counterparty_country is not distinct from v_cp_country then
        v_duplicates := v_duplicates || v_ext;
      else
        v_conflicts := v_conflicts || v_ext;
      end if;
      continue;
    end if;

    insert into public.transactions (
      tenant_id, external_id, ts, from_account, to_account, amount, currency, amount_received,
      currency_received, payment_format, counterparty_name, counterparty_country, batch_id
    ) values (
      p_tenant_id, v_ext, v_ts, v_from, v_to, v_amount, v_currency, v_amount_r,
      v_currency_r, v_format, v_cp_name, v_cp_country, v_batch_id
    );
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
    else
      v_created := v_created || v_id;
    end if;
    v_id := null;
  end loop;
  return jsonb_build_object('created', to_jsonb(v_created), 'existing', v_existing);
end;
$$;

-- Record the sanctions list versions that screened a batch (also when nothing matched).
create or replace function public.aml_record_screening(p_tenant_id uuid, p_batch_id uuid, p_versions jsonb)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_v jsonb;
  v_version_id uuid;
  v_n integer := 0;
begin
  if not exists (select 1 from public.ingest_batches b join public.tenants t on t.id = b.tenant_id and t.disabled_at is null
                 where b.id = p_batch_id and b.tenant_id = p_tenant_id) then
    raise exception '[AML_NOT_FOUND] batch not found for this tenant' using errcode = 'P0404';
  end if;
  if p_versions is null or jsonb_typeof(p_versions) <> 'array' or jsonb_array_length(p_versions) = 0 then
    raise exception '[AML_VALIDATION] versions must be a non-empty array' using errcode = '22023';
  end if;
  for v_v in select value from jsonb_array_elements(p_versions) order by value->>'list' loop
    begin
      insert into public.sanctions_list_versions (list, version, sha256, entry_count, fetched_at)
      values (v_v->>'list', v_v->>'version', v_v->>'sha256', (v_v->>'entry_count')::integer, (v_v->>'fetched_at')::timestamptz)
      on conflict (list, sha256) do nothing;
      select id into v_version_id from public.sanctions_list_versions
      where list = v_v->>'list' and sha256 = v_v->>'sha256';
      insert into public.batch_screenings (batch_id, tenant_id, list_version_id, names_screened, hits)
      values (p_batch_id, p_tenant_id, v_version_id, (v_v->>'names_screened')::integer, (v_v->>'hits')::integer)
      on conflict (batch_id, list_version_id) do nothing;
    exception
      when not_null_violation or check_violation or invalid_text_representation or numeric_value_out_of_range
           or invalid_datetime_format or datetime_field_overflow then
        raise exception '[AML_VALIDATION] screening version %: %', v_v->>'list', sqlerrm using errcode = '22023';
    end;
    v_n := v_n + 1;
  end loop;
  return v_n;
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
set search_path = pg_catalog, pg_temp
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
  v_case uuid;
  v_n int;
begin
  if p_alert_ids is null or cardinality(p_alert_ids) = 0 or cardinality(p_alert_ids) > 500 then
    raise exception '[AML_VALIDATION] a case needs 1 to 500 alerts' using errcode = '22023';
  end if;
  if p_title is null or length(btrim(p_title)) not between 1 and 200 then
    raise exception '[AML_VALIDATION] a case title holds 1 to 200 characters' using errcode = '22023';
  end if;
  -- Lock in id order so concurrent openings with overlapping alerts cannot deadlock.
  perform 1 from public.alerts
  where id = any (p_alert_ids) and tenant_id = p_tenant_id
  order by id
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
set search_path = pg_catalog, pg_temp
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
set search_path = pg_catalog, pg_temp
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

-- The note signature gained p_expected_revision: drop the earlier one on upgrade.
drop function if exists public.aml_case_note(uuid, uuid, uuid, text);

create or replace function public.aml_case_note(
  p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_note text, p_expected_revision integer
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
  v_case public.cases%rowtype;
begin
  if p_note is null or length(btrim(p_note)) = 0 or length(p_note) > 4000 then
    raise exception '[AML_VALIDATION] a note holds 1 to 4000 characters' using errcode = '22023';
  end if;
  -- A note changes what a reviewer must have read: it bumps the revision like every other case write.
  v_case := public.aml_lock_case(p_tenant_id, p_case_id, p_expected_revision);
  update public.cases set revision = revision + 1 where id = p_case_id;
  perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'note',
    jsonb_build_object('note', p_note));
  return v_case.revision + 1;
end;
$$;

create or replace function public.aml_case_propose(
  p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_decision text, p_reason text, p_expected_revision integer
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
  v_case public.cases%rowtype := public.aml_lock_case(p_tenant_id, p_case_id, p_expected_revision);
begin
  if v_case.status <> 'open' then
    raise exception '[AML_CONFLICT] only an open case can be proposed for review' using errcode = 'P0409';
  end if;
  if p_decision is null or p_decision not in ('str_filed', 'no_action') then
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
set search_path = pg_catalog, pg_temp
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
language plpgsql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if (p_before_created_at is null) <> (p_before_id is null) then
    raise exception '[AML_VALIDATION] a cursor needs both created_at and id' using errcode = '22023';
  end if;
  return query
  select a.* from public.alerts a
  join public.tenants t on t.id = a.tenant_id and t.disabled_at is null
  where a.tenant_id = p_tenant_id
    and (p_status is null or a.status = p_status)
    and (p_before_created_at is null or (a.created_at, a.id) < (p_before_created_at, p_before_id))
  order by a.created_at desc, a.id desc
  limit least(greatest(coalesce(p_limit, 50), 1), 200);
end;
$$;

create or replace function public.aml_read_case(p_tenant_id uuid, p_case_id uuid)
returns jsonb
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select jsonb_build_object(
    'case', to_jsonb(c),
    'alerts', coalesce((select jsonb_agg(to_jsonb(a) order by a.created_at, a.id)
                        from public.case_alerts ca join public.alerts a on a.id = ca.alert_id
                        where ca.case_id = c.id), '[]'::jsonb),
    'events', coalesce((select jsonb_agg(to_jsonb(e) order by e.id)
                        from public.case_events e where e.case_id = c.id), '[]'::jsonb)
  )
  from public.cases c
  join public.tenants t on t.id = c.tenant_id and t.disabled_at is null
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
alter table public.batch_screenings         owner to aml_owner;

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
alter table public.batch_screenings         enable row level security;

revoke all on table
  public.tenants, public.tenant_members, public.api_keys, public.ingest_batches, public.transactions,
  public.alerts, public.cases, public.case_alerts, public.case_events, public.sanctions_list_versions,
  public.batch_screenings
from public, anon, authenticated, service_role;

-- The identity sequence of case_events gets Supabase's default sequence grants: remove them all.
revoke all on sequence public.case_events_id_seq from public, anon, authenticated, service_role;

alter function public.aml_reject_mutation() owner to aml_owner;
alter function public.aml_member_role(uuid, uuid) owner to aml_owner;
alter function public.aml_require_role(uuid, uuid, text[]) owner to aml_owner;
alter function public.aml_append_case_event(uuid, uuid, uuid, text, text, jsonb) owner to aml_owner;
alter function public.aml_resolve_api_key(text) owner to aml_owner;
alter function public.aml_ingest_batch(uuid, uuid, text, text, jsonb) owner to aml_owner;
alter function public.aml_upsert_alerts(uuid, jsonb) owner to aml_owner;
alter function public.aml_record_screening(uuid, uuid, jsonb) owner to aml_owner;
alter function public.aml_case_open(uuid, uuid, uuid[], text) owner to aml_owner;
alter function public.aml_lock_case(uuid, uuid, integer) owner to aml_owner;
alter function public.aml_case_assign(uuid, uuid, uuid, uuid, integer) owner to aml_owner;
alter function public.aml_case_note(uuid, uuid, uuid, text, integer) owner to aml_owner;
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
  public.aml_record_screening(uuid, uuid, jsonb),
  public.aml_case_open(uuid, uuid, uuid[], text),
  public.aml_case_assign(uuid, uuid, uuid, uuid, integer),
  public.aml_case_note(uuid, uuid, uuid, text, integer),
  public.aml_case_propose(uuid, uuid, uuid, text, text, integer),
  public.aml_case_review(uuid, uuid, uuid, text, text, integer),
  public.aml_read_alerts(uuid, text, integer, timestamptz, uuid),
  public.aml_read_case(uuid, uuid)
from public, anon, authenticated, service_role;

grant execute on function
  public.aml_resolve_api_key(text),
  public.aml_ingest_batch(uuid, uuid, text, text, jsonb),
  public.aml_upsert_alerts(uuid, jsonb),
  public.aml_record_screening(uuid, uuid, jsonb),
  public.aml_case_open(uuid, uuid, uuid[], text),
  public.aml_case_assign(uuid, uuid, uuid, uuid, integer),
  public.aml_case_note(uuid, uuid, uuid, text, integer),
  public.aml_case_propose(uuid, uuid, uuid, text, text, integer),
  public.aml_case_review(uuid, uuid, uuid, text, text, integer),
  public.aml_read_alerts(uuid, text, integer, timestamptz, uuid),
  public.aml_read_case(uuid, uuid)
to service_role;

-- =============================================================================
-- aml-cycle-detection: service reads and onboarding (AML T3)
-- Migration: 20261222_aml_service_reads.sql
--
-- - aml_read_account_history: the stored transactions touching a set of accounts in a time window, as
--   known when a given batch was stored. The ingest API feeds them to the transaction model as history.
-- - aml_create_tenant, aml_create_api_key, aml_add_member: onboarding operations run by the operator
--   with the service-role key. Keys arrive already hashed; the plain key never reaches the database.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

create index if not exists transactions_tenant_ts_from_idx on public.transactions (tenant_id, ts, from_account);

-- Per-tenant batch order. aml_ingest_batch inserts the batch row after taking the tenant's ingest lock,
-- so a BEFORE INSERT trigger that takes max(seq) + 1 numbers batches in the order they were stored.
-- now() cannot do this: it is the start time of the SQL transaction, taken before the lock.
alter table public.ingest_batches add column if not exists seq bigint;
do $$
begin
  update public.ingest_batches b set seq = s.n
  from (select id, row_number() over (partition by tenant_id order by created_at, id) as n
        from public.ingest_batches) s
  where s.id = b.id and b.seq is null;
end
$$;
alter table public.ingest_batches alter column seq set not null;
create unique index if not exists ingest_batches_tenant_seq_idx on public.ingest_batches (tenant_id, seq);

create or replace function public.aml_assign_batch_seq()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  select coalesce(max(seq), 0) + 1 into new.seq from public.ingest_batches where tenant_id = new.tenant_id;
  -- The batch row is inserted after the tenant's ingest lock is taken: stamp the wall-clock time now, so
  -- created_at follows the same order as seq (now() would be the SQL transaction's start, before the lock).
  new.created_at := clock_timestamp();
  return new;
end;
$$;

-- A transaction is received when its batch is stored: the same post-lock time as the batch row.
create or replace function public.aml_stamp_received_at()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if new.ts <> date_trunc('second', new.ts) then
    raise exception '[AML_VALIDATION] row %: ts must have whole seconds', new.external_id using errcode = '22023';
  end if;
  select b.created_at into new.received_at from public.ingest_batches b where b.id = new.batch_id;
  return new;
end;
$$;
drop trigger if exists trg_transactions_received_at on public.transactions;
create trigger trg_transactions_received_at before insert on public.transactions
  for each row execute function public.aml_stamp_received_at();
alter function public.aml_stamp_received_at() owner to aml_owner;
revoke all on function public.aml_stamp_received_at() from public, anon, authenticated, service_role;

-- The model's features use one-second resolution: stored timestamps are whole seconds, whoever calls.
do $$
begin
  if not exists (select 1 from pg_constraint where conname = 'transactions_ts_whole_seconds') then
    alter table public.transactions add constraint transactions_ts_whole_seconds check (ts = date_trunc('second', ts));
  end if;
end
$$;
drop trigger if exists trg_ingest_batches_seq on public.ingest_batches;
create trigger trg_ingest_batches_seq before insert on public.ingest_batches
  for each row execute function public.aml_assign_batch_seq();
alter function public.aml_assign_batch_seq() owner to aml_owner;
revoke all on function public.aml_assign_batch_seq() from public, anon, authenticated, service_role;

-- History for one ingest batch, newest first, one keyset page at a time. Only transactions from batches
-- stored up to and including that batch count (by the per-tenant batch seq), so a replay re-scores
-- with exactly the same history even if older-dated transactions arrived later. Pages hold at most 1000
-- rows, within PostgREST's default row cap.
drop function if exists public.aml_read_account_history(uuid, text[], timestamptz, timestamptz, integer);

create or replace function public.aml_read_account_history(
  p_tenant_id uuid, p_batch_id uuid, p_accounts text[], p_since timestamptz, p_until timestamptz,
  p_before_ts timestamptz, p_before_id text, p_limit integer
)
returns table (
  external_id text, ts timestamptz, from_account text, to_account text, amount numeric, currency text,
  amount_received numeric, currency_received text, payment_format text
)
language plpgsql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_seq bigint;
begin
  if p_tenant_id is null or p_since is null or p_until is null or not isfinite(p_since) or not isfinite(p_until)
     or p_until < p_since then
    raise exception '[AML_VALIDATION] tenant and a finite, ordered time window are required' using errcode = '22023';
  end if;
  if p_until - p_since > interval '31 days' then
    raise exception '[AML_VALIDATION] the history window is at most 31 days' using errcode = '22023';
  end if;
  if p_accounts is null or cardinality(p_accounts) = 0 or cardinality(p_accounts) > 20000 then
    raise exception '[AML_VALIDATION] 1 to 20000 accounts are required' using errcode = '22023';
  end if;
  if (p_before_ts is null) <> (p_before_id is null) then
    raise exception '[AML_VALIDATION] a cursor needs both ts and external_id' using errcode = '22023';
  end if;
  select b.seq into v_seq
  from public.ingest_batches b join public.tenants tn on tn.id = b.tenant_id and tn.disabled_at is null
  where b.id = p_batch_id and b.tenant_id = p_tenant_id;
  if v_seq is null then
    raise exception '[AML_NOT_FOUND] batch not found for this tenant' using errcode = 'P0404';
  end if;
  return query
  select t.external_id, t.ts, t.from_account, t.to_account, t.amount, t.currency,
         t.amount_received, t.currency_received, t.payment_format
  from public.transactions t
  join public.ingest_batches tb on tb.id = t.batch_id and tb.tenant_id = t.tenant_id
  where t.tenant_id = p_tenant_id
    and tb.seq <= v_seq
    and t.ts >= p_since and t.ts <= p_until
    and (t.from_account = any (p_accounts) or t.to_account = any (p_accounts))
    and (p_before_ts is null or (t.ts, t.external_id) < (p_before_ts, p_before_id))
  order by t.ts desc, t.external_id desc
  limit least(greatest(coalesce(p_limit, 1000), 1), 1000);
end;
$$;

-- When the database stored a batch (the received_at of its rows). Alerts raised for the batch use it as
-- as_of, so their point in time comes from the database clock, never from the API host's clock.
create or replace function public.aml_batch_received_at(p_tenant_id uuid, p_batch_id uuid)
returns timestamptz
language plpgsql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_at timestamptz;
begin
  select b.created_at into v_at
  from public.ingest_batches b join public.tenants t on t.id = b.tenant_id and t.disabled_at is null
  where b.id = p_batch_id and b.tenant_id = p_tenant_id;
  if v_at is null then
    raise exception '[AML_NOT_FOUND] batch not found for this tenant' using errcode = 'P0404';
  end if;
  return v_at;
end;
$$;

create or replace function public.aml_create_tenant(p_name text, p_base_currency text)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_id uuid;
begin
  if p_name is null or length(btrim(p_name)) not between 1 and 120 then
    raise exception '[AML_VALIDATION] tenant name holds 1 to 120 characters' using errcode = '22023';
  end if;
  if p_base_currency is null or p_base_currency !~ '^[A-Z]{3}$' then
    raise exception '[AML_VALIDATION] base currency must be an ISO 4217 code' using errcode = '22023';
  end if;
  insert into public.tenants (name, base_currency) values (btrim(p_name), p_base_currency)
  on conflict (name) do nothing
  returning id into v_id;
  if v_id is null then
    raise exception '[AML_CONFLICT] a tenant with this name exists' using errcode = 'P0409';
  end if;
  return v_id;
end;
$$;

create or replace function public.aml_create_api_key(p_tenant_id uuid, p_prefix text, p_key_sha256 text, p_label text)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_id uuid;
begin
  if not exists (select 1 from public.tenants where id = p_tenant_id and disabled_at is null) then
    raise exception '[AML_FORBIDDEN] Unknown or disabled tenant' using errcode = '42501';
  end if;
  if p_prefix is null or p_prefix !~ '^[A-Za-z0-9_]{6,16}$'
     or p_key_sha256 is null or p_key_sha256 !~ '^[0-9a-f]{64}$' then
    raise exception '[AML_VALIDATION] key prefix or hash is malformed' using errcode = '22023';
  end if;
  insert into public.api_keys (tenant_id, prefix, key_sha256, label)
  values (p_tenant_id, p_prefix, p_key_sha256, nullif(btrim(p_label), ''))
  returning id into v_id;
  return v_id;
exception when unique_violation then
  raise exception '[AML_CONFLICT] key prefix or hash already exists' using errcode = 'P0409';
end;
$$;

create or replace function public.aml_add_member(p_tenant_id uuid, p_user_id uuid, p_role text)
returns void
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if not exists (select 1 from public.tenants where id = p_tenant_id and disabled_at is null) then
    raise exception '[AML_FORBIDDEN] Unknown or disabled tenant' using errcode = '42501';
  end if;
  if p_user_id is null or p_role is null or p_role not in ('analyst', 'reviewer', 'admin') then
    raise exception '[AML_VALIDATION] user and a role (analyst, reviewer, admin) are required' using errcode = '22023';
  end if;
  insert into public.tenant_members (tenant_id, user_id, role) values (p_tenant_id, p_user_id, p_role)
  on conflict (tenant_id, user_id) do update set role = excluded.role;
end;
$$;

alter function public.aml_read_account_history(uuid, uuid, text[], timestamptz, timestamptz, timestamptz, text, integer) owner to aml_owner;
alter function public.aml_batch_received_at(uuid, uuid) owner to aml_owner;
alter function public.aml_create_tenant(text, text) owner to aml_owner;
alter function public.aml_create_api_key(uuid, text, text, text) owner to aml_owner;
alter function public.aml_add_member(uuid, uuid, text) owner to aml_owner;

revoke all on function
  public.aml_read_account_history(uuid, uuid, text[], timestamptz, timestamptz, timestamptz, text, integer),
  public.aml_batch_received_at(uuid, uuid),
  public.aml_create_tenant(text, text),
  public.aml_create_api_key(uuid, text, text, text),
  public.aml_add_member(uuid, uuid, text)
from public, anon, authenticated, service_role;

grant execute on function
  public.aml_read_account_history(uuid, uuid, text[], timestamptz, timestamptz, timestamptz, text, integer),
  public.aml_batch_received_at(uuid, uuid),
  public.aml_create_tenant(text, text),
  public.aml_create_api_key(uuid, text, text, text),
  public.aml_add_member(uuid, uuid, text)
to service_role;

-- =============================================================================
-- aml-cycle-detection: continuous typology detection (AML T4)
-- Migration: 20261223_aml_detection.sql
--
-- Adds:
--   - aml_list_active_tenants(p_after, p_limit): active tenant IDs for scheduled sweeps, keyset pages of <= 1000.
--   - aml_read_tenant_window(...): point-in-time keyset-paged window read of a tenant's
--     transactions (p_since <= ts <= p_until, received_at <= p_received_by), newest first,
--     max 1000 rows per page, rejecting windows over 31 days and infinite timestamps.
--   - aml_detection_runs: append-only log of per-tenant detection runs (same immutability
--     trigger as case_events).
--   - aml_record_detection_run(...): inserts one detection run record.
--
-- Same security model as 20261221_aml_core.sql:
--   - SECURITY DEFINER, owned by aml_owner, search_path = pg_catalog, pg_temp.
--   - RLS enabled on every new table; all table/sequence privileges revoked from API roles.
--   - EXECUTE revoked from public, anon, authenticated, service_role; granted to service_role.
-- Idempotent DDL: safe to re-run.
-- =============================================================================

-- Index supporting newest-first keyset paging per tenant over (ts, id).
create index if not exists transactions_tenant_ts_id_idx
  on public.transactions (tenant_id, ts desc, id desc);

-- -----------------------------------------------------------------------------
-- 1. Append-only detection run log
-- -----------------------------------------------------------------------------
create table if not exists public.aml_detection_runs (
  id              bigint generated always as identity primary key,
  tenant_id       uuid not null references public.tenants(id),
  window_since    timestamptz not null,
  window_until    timestamptz not null,
  as_of           timestamptz not null,
  rows_read       integer not null check (rows_read >= 0),
  rows_skipped    integer not null check (rows_skipped >= 0 and rows_skipped <= rows_read),
  detections      integer not null check (detections >= 0),
  alerts_created  integer not null check (alerts_created >= 0),
  status          text not null check (status in ('ok', 'error')),
  details         jsonb not null default '{}'::jsonb,
  created_at      timestamptz not null default now(),
  check (isfinite(window_since) and isfinite(window_until) and isfinite(as_of)),
  check (window_since <= window_until),
  check (window_until - window_since <= interval '31 days'),
  check (window_until <= as_of),
  check (as_of <= created_at)
);
create index if not exists aml_detection_runs_tenant_idx
  on public.aml_detection_runs (tenant_id, created_at desc, id desc);

drop trigger if exists trg_aml_detection_runs_no_update_delete on public.aml_detection_runs;
create trigger trg_aml_detection_runs_no_update_delete
  before update or delete on public.aml_detection_runs
  for each row execute function public.aml_reject_mutation();
drop trigger if exists trg_aml_detection_runs_no_truncate on public.aml_detection_runs;
create trigger trg_aml_detection_runs_no_truncate
  before truncate on public.aml_detection_runs
  for each statement execute function public.aml_reject_mutation();

-- -----------------------------------------------------------------------------
-- 2. Detection RPCs
-- -----------------------------------------------------------------------------
-- Keyset pages by id (PostgREST returns at most 1000 rows per call, so the sweep pages through).
drop function if exists public.aml_list_active_tenants();
create or replace function public.aml_list_active_tenants(p_after uuid, p_limit integer)
returns table (id uuid)
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select t.id
  from public.tenants t
  where t.disabled_at is null and (p_after is null or t.id > p_after)
  order by t.id
  limit least(greatest(coalesce(p_limit, 1000), 1), 1000);
$$;

create or replace function public.aml_read_tenant_window(
  p_tenant_id   uuid,
  p_since       timestamptz,
  p_until       timestamptz,
  p_received_by timestamptz,
  p_before_ts   timestamptz,
  p_before_id   uuid,
  p_limit       integer
)
returns table (
  id                uuid,
  external_id       text,
  ts                timestamptz,
  from_account      text,
  to_account        text,
  amount            numeric,
  currency          text,
  amount_received   numeric,
  currency_received text,
  payment_format    text,
  received_at       timestamptz
)
language plpgsql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if p_tenant_id is null
     or p_since is null or p_until is null or p_received_by is null
     or not isfinite(p_since) or not isfinite(p_until) or not isfinite(p_received_by)
     or p_until < p_since then
    raise exception '[AML_VALIDATION] tenant and finite, ordered window timestamps are required'
      using errcode = '22023';
  end if;
  if p_until - p_since > interval '31 days' then
    raise exception '[AML_VALIDATION] detection window is at most 31 days'
      using errcode = '22023';
  end if;
  if (p_before_ts is null) <> (p_before_id is null) then
    raise exception '[AML_VALIDATION] a cursor needs both ts and id'
      using errcode = '22023';
  end if;
  if p_before_ts is not null and not isfinite(p_before_ts) then
    raise exception '[AML_VALIDATION] cursor ts must be finite'
      using errcode = '22023';
  end if;

  return query
  select t.id, t.external_id, t.ts, t.from_account, t.to_account, t.amount, t.currency,
         t.amount_received, t.currency_received, t.payment_format, t.received_at
  from public.transactions t
  join public.tenants tn on tn.id = t.tenant_id and tn.disabled_at is null
  where t.tenant_id = p_tenant_id
    and t.ts >= p_since and t.ts <= p_until
    and t.received_at <= p_received_by
    and (p_before_ts is null or (t.ts, t.id) < (p_before_ts, p_before_id))
  order by t.ts desc, t.id desc
  limit least(greatest(coalesce(p_limit, 1000), 1), 1000);
end;
$$;

create or replace function public.aml_record_detection_run(
  p_tenant_id      uuid,
  p_window_since   timestamptz,
  p_window_until   timestamptz,
  p_as_of          timestamptz,
  p_rows_read      integer,
  p_rows_skipped   integer,
  p_detections     integer,
  p_alerts_created integer,
  p_status         text,
  p_details        jsonb default '{}'::jsonb
)
returns bigint
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_id bigint;
begin
  if p_tenant_id is null
     or not exists (select 1 from public.tenants where id = p_tenant_id and disabled_at is null) then
    raise exception '[AML_FORBIDDEN] Unknown or disabled tenant' using errcode = '42501';
  end if;
  if p_window_since is null or p_window_until is null or p_as_of is null
     or not isfinite(p_window_since) or not isfinite(p_window_until) or not isfinite(p_as_of) then
    raise exception '[AML_VALIDATION] window_since, window_until and as_of must be finite timestamps'
      using errcode = '22023';
  end if;
  if p_window_until < p_window_since or p_window_until - p_window_since > interval '31 days' then
    raise exception '[AML_VALIDATION] detection window must be ordered and at most 31 days'
      using errcode = '22023';
  end if;
  if p_window_until > p_as_of or p_as_of > now() then
    raise exception '[AML_VALIDATION] window_until must be <= as_of and as_of cannot be in the future'
      using errcode = '22023';
  end if;
  if p_rows_read is null or p_rows_read < 0
     or p_rows_skipped is null or p_rows_skipped < 0 or p_rows_skipped > p_rows_read
     or p_detections is null or p_detections < 0
     or p_alerts_created is null or p_alerts_created < 0 then
    raise exception '[AML_VALIDATION] run counts must be non-negative and rows_skipped <= rows_read'
      using errcode = '22023';
  end if;
  if p_status is null or p_status not in ('ok', 'error') then
    raise exception '[AML_VALIDATION] status must be ok or error' using errcode = '22023';
  end if;
  if p_details is not null and jsonb_typeof(p_details) <> 'object' then
    raise exception '[AML_VALIDATION] details must be a JSON object' using errcode = '22023';
  end if;

  insert into public.aml_detection_runs (
    tenant_id, window_since, window_until, as_of,
    rows_read, rows_skipped, detections, alerts_created, status, details
  ) values (
    p_tenant_id, p_window_since, p_window_until, p_as_of,
    p_rows_read, p_rows_skipped, p_detections, p_alerts_created, p_status,
    coalesce(p_details, '{}'::jsonb)
  )
  returning id into v_id;

  return v_id;
end;
$$;

-- -----------------------------------------------------------------------------
-- 3. Ownership, RLS and grants
-- -----------------------------------------------------------------------------
alter table public.aml_detection_runs owner to aml_owner;
alter table public.aml_detection_runs enable row level security;

revoke all on table public.aml_detection_runs from public, anon, authenticated, service_role;
revoke all on sequence public.aml_detection_runs_id_seq from public, anon, authenticated, service_role;

alter function public.aml_list_active_tenants(uuid, integer) owner to aml_owner;
alter function public.aml_read_tenant_window(uuid, timestamptz, timestamptz, timestamptz, timestamptz, uuid, integer) owner to aml_owner;
alter function public.aml_record_detection_run(uuid, timestamptz, timestamptz, timestamptz, integer, integer, integer, integer, text, jsonb) owner to aml_owner;

revoke all on function
  public.aml_list_active_tenants(uuid, integer),
  public.aml_read_tenant_window(uuid, timestamptz, timestamptz, timestamptz, timestamptz, uuid, integer),
  public.aml_record_detection_run(uuid, timestamptz, timestamptz, timestamptz, integer, integer, integer, integer, text, jsonb)
from public, anon, authenticated, service_role;

-- The database clock: a run's as_of comes from here, never from the job host's clock (a host clock ahead
-- of the database would make every alert "in the future" and be rejected).
create or replace function public.aml_db_now()
returns timestamptz
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$ select now(); $$;
alter function public.aml_db_now() owner to aml_owner;
revoke all on function public.aml_db_now() from public, anon, authenticated, service_role;

grant execute on function
  public.aml_db_now(),
  public.aml_list_active_tenants(uuid, integer),
  public.aml_read_tenant_window(uuid, timestamptz, timestamptz, timestamptz, timestamptz, uuid, integer),
  public.aml_record_detection_run(uuid, timestamptz, timestamptz, timestamptz, integer, integer, integer, integer, text, jsonb)
to service_role;

-- =============================================================================
-- aml-cycle-detection: analyst reads for the case-management API (AML T5)
-- Migration: 20261224_aml_cases_api.sql
--
-- - aml_my_memberships: the active tenants a signed-in user belongs to, and the user's role in each.
--   The API checks membership with it before serving any tenant read.
-- - aml_read_cases: a tenant's cases, newest first, in keyset pages.
-- - aml_read_transactions: a tenant's transactions by external id, used for case detail and STR drafts.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

create or replace function public.aml_my_memberships(p_user_id uuid)
returns table (tenant_id uuid, tenant_name text, role text)
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select t.id, t.name, m.role
  from public.tenant_members m
  join public.tenants t on t.id = m.tenant_id and t.disabled_at is null
  where m.user_id = p_user_id
  order by t.name;
$$;

create or replace function public.aml_read_cases(
  p_tenant_id uuid, p_status text, p_limit integer, p_before_created_at timestamptz, p_before_id uuid
)
returns setof public.cases
language plpgsql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if (p_before_created_at is null) <> (p_before_id is null) then
    raise exception '[AML_VALIDATION] a cursor needs both created_at and id' using errcode = '22023';
  end if;
  if p_status is not null and p_status not in ('open', 'under_review', 'closed') then
    raise exception '[AML_VALIDATION] status must be open, under_review or closed' using errcode = '22023';
  end if;
  return query
  select c.* from public.cases c
  join public.tenants t on t.id = c.tenant_id and t.disabled_at is null
  where c.tenant_id = p_tenant_id
    and (p_status is null or c.status = p_status)
    and (p_before_created_at is null or (c.created_at, c.id) < (p_before_created_at, p_before_id))
  order by c.created_at desc, c.id desc
  limit least(greatest(coalesce(p_limit, 50), 1), 200);
end;
$$;

create or replace function public.aml_read_transactions(p_tenant_id uuid, p_external_ids text[])
returns table (
  external_id text, ts timestamptz, from_account text, to_account text, amount numeric, currency text,
  amount_received numeric, currency_received text, payment_format text, counterparty_name text,
  counterparty_country text, received_at timestamptz
)
language plpgsql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if p_external_ids is null or cardinality(p_external_ids) = 0 or cardinality(p_external_ids) > 1000 then
    raise exception '[AML_VALIDATION] 1 to 1000 external ids are required' using errcode = '22023';
  end if;
  return query
  select x.external_id, x.ts, x.from_account, x.to_account, x.amount, x.currency, x.amount_received,
         x.currency_received, x.payment_format, x.counterparty_name, x.counterparty_country, x.received_at
  from public.transactions x
  join public.tenants t on t.id = x.tenant_id and t.disabled_at is null
  where x.tenant_id = p_tenant_id and x.external_id = any (p_external_ids)
  order by x.ts, x.external_id;
end;
$$;

alter function public.aml_my_memberships(uuid) owner to aml_owner;
alter function public.aml_read_cases(uuid, text, integer, timestamptz, uuid) owner to aml_owner;
alter function public.aml_read_transactions(uuid, text[]) owner to aml_owner;

revoke all on function
  public.aml_my_memberships(uuid),
  public.aml_read_cases(uuid, text, integer, timestamptz, uuid),
  public.aml_read_transactions(uuid, text[])
from public, anon, authenticated, service_role;

grant execute on function
  public.aml_my_memberships(uuid),
  public.aml_read_cases(uuid, text, integer, timestamptz, uuid),
  public.aml_read_transactions(uuid, text[])
to service_role;

-- =============================================================================
-- aml-cycle-detection: atomic sanctions-screening commit (AML T3b)
-- Migration: 20261225_aml_screening_commit.sql
--
-- aml_screen_commit stores a batch's sanctions alerts and the list versions that screened it in one
-- transaction. Either both are stored or neither is. A batch that was already screened is left as it
-- is, so a replay after a snapshot refresh cannot mix alerts of one list version with the record of
-- another.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

create or replace function public.aml_screen_commit(p_tenant_id uuid, p_batch_id uuid, p_versions jsonb, p_alerts jsonb)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_created jsonb := '[]'::jsonb;
  v_chunk jsonb;
  v_res jsonb;
  v_total integer := coalesce(jsonb_array_length(p_alerts), 0);
  v_i integer := 0;
  v_n integer;
begin
  -- One screening commit per batch at a time.
  perform pg_advisory_xact_lock(hashtextextended('aml_screen:' || p_batch_id::text, 0));
  if exists (select 1 from public.batch_screenings where batch_id = p_batch_id and tenant_id = p_tenant_id) then
    return jsonb_build_object('already_screened', true, 'created', '[]'::jsonb, 'versions_recorded', 0);
  end if;
  -- aml_upsert_alerts takes at most 5000 alerts per call: commit them in slices, still in this transaction.
  while v_i < v_total loop
    select jsonb_agg(e order by ord) into v_chunk
    from jsonb_array_elements(p_alerts) with ordinality as x(e, ord)
    where ord > v_i and ord <= v_i + 5000;
    v_res := public.aml_upsert_alerts(p_tenant_id, v_chunk);
    v_created := v_created || coalesce(v_res->'created', '[]'::jsonb);
    v_i := v_i + 5000;
  end loop;
  v_n := public.aml_record_screening(p_tenant_id, p_batch_id, p_versions);
  return jsonb_build_object('already_screened', false, 'created', v_created, 'versions_recorded', v_n);
end;
$$;

-- What screened a batch, as recorded: a replay reports this instead of re-screening.
create or replace function public.aml_read_batch_screening(p_tenant_id uuid, p_batch_id uuid)
returns table (list text, version text, names_screened integer, hits integer, screened_at timestamptz)
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select v.list, v.version, s.names_screened, s.hits, s.screened_at
  from public.batch_screenings s
  join public.sanctions_list_versions v on v.id = s.list_version_id
  join public.tenants t on t.id = s.tenant_id and t.disabled_at is null
  where s.batch_id = p_batch_id and s.tenant_id = p_tenant_id
  order by v.list;
$$;

alter function public.aml_read_batch_screening(uuid, uuid) owner to aml_owner;
revoke all on function public.aml_read_batch_screening(uuid, uuid) from public, anon, authenticated, service_role;
grant execute on function public.aml_read_batch_screening(uuid, uuid) to service_role;

alter function public.aml_screen_commit(uuid, uuid, jsonb, jsonb) owner to aml_owner;
revoke all on function public.aml_screen_commit(uuid, uuid, jsonb, jsonb) from public, anon, authenticated, service_role;
grant execute on function public.aml_screen_commit(uuid, uuid, jsonb, jsonb) to service_role;

-- =============================================================================
-- aml-cycle-detection: case reasons and notes ignore all surrounding whitespace (AML T5 follow-up)
-- Migration: 20261226_aml_case_reason_whitespace.sql
--
-- btrim() only strips spaces, so a reason of tabs and line breaks passed the 10-character check in
-- aml_case_propose / aml_case_review, and a note of line breaks passed aml_case_note. The checks now
-- strip every leading and trailing whitespace character (regex \s: space, tab, line feed, carriage
-- return, vertical tab, form feed), matching the API's str.strip() check. Stored text is unchanged.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

create or replace function public.aml_case_note(
  p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_note text, p_expected_revision integer
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
  v_case public.cases%rowtype;
begin
  if p_note is null or length(regexp_replace(p_note, '^\s+|\s+$', '', 'g')) = 0 or length(p_note) > 4000 then
    raise exception '[AML_VALIDATION] a note holds 1 to 4000 characters' using errcode = '22023';
  end if;
  -- A note changes what a reviewer must have read: it bumps the revision like every other case write.
  v_case := public.aml_lock_case(p_tenant_id, p_case_id, p_expected_revision);
  update public.cases set revision = revision + 1 where id = p_case_id;
  perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'note',
    jsonb_build_object('note', p_note));
  return v_case.revision + 1;
end;
$$;

create or replace function public.aml_case_propose(
  p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_decision text, p_reason text, p_expected_revision integer
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
  v_case public.cases%rowtype := public.aml_lock_case(p_tenant_id, p_case_id, p_expected_revision);
begin
  if v_case.status <> 'open' then
    raise exception '[AML_CONFLICT] only an open case can be proposed for review' using errcode = 'P0409';
  end if;
  if p_decision is null or p_decision not in ('str_filed', 'no_action') then
    raise exception '[AML_VALIDATION] decision must be str_filed or no_action' using errcode = '22023';
  end if;
  if p_reason is null or length(regexp_replace(p_reason, '^\s+|\s+$', '', 'g')) < 10 then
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
set search_path = pg_catalog, pg_temp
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
  if p_reason is null or length(regexp_replace(p_reason, '^\s+|\s+$', '', 'g')) < 10 then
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

alter function public.aml_case_note(uuid, uuid, uuid, text, integer) owner to aml_owner;
alter function public.aml_case_propose(uuid, uuid, uuid, text, text, integer) owner to aml_owner;
alter function public.aml_case_review(uuid, uuid, uuid, text, text, integer) owner to aml_owner;

revoke all on function
  public.aml_case_note(uuid, uuid, uuid, text, integer),
  public.aml_case_propose(uuid, uuid, uuid, text, text, integer),
  public.aml_case_review(uuid, uuid, uuid, text, text, integer)
from public, anon, authenticated, service_role;

grant execute on function
  public.aml_case_note(uuid, uuid, uuid, text, integer),
  public.aml_case_propose(uuid, uuid, uuid, text, text, integer),
  public.aml_case_review(uuid, uuid, uuid, text, text, integer)
to service_role;

-- =============================================================================
-- aml-cycle-detection: ingest replay tenant check and whole-second timestamps (AML T3 follow-up)
-- Migration: 20261227_aml_ingest_replay_tenant_check.sql
--
-- aml_ingest_batch returned a stored result for a replayed Idempotency-Key before it re-checked the
-- tenant after taking the per-tenant lock, so a tenant disabled while the call waited could still get
-- a replay result. The FOR SHARE tenant check now runs right after the lock, above the replay branch.
-- It also rejects a ts with fractions of a second before looking up an existing external id: such a row
-- was reported as a conflict instead of [AML_VALIDATION] (the insert trigger only covered new rows).
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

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
set search_path = pg_catalog, pg_temp
as $$
declare
  v_existing public.ingest_batches%rowtype;
  v_batch_id uuid := gen_random_uuid();
  v_row jsonb;
  v_ext text;
  v_dup text;
  v_old public.transactions%rowtype;
  v_inserted text[] := '{}';
  v_duplicates text[] := '{}';
  v_conflicts text[] := '{}';
  v_result jsonb;
  v_n integer;
  -- canonical values of the current row (validated before any comparison or insert)
  v_ts timestamptz;
  v_from text;
  v_to text;
  v_amount numeric;
  v_currency text;
  v_amount_r numeric;
  v_currency_r text;
  v_format text;
  v_cp_name text;
  v_cp_country text;
begin
  if p_tenant_id is null or p_idempotency_key is null then
    raise exception '[AML_VALIDATION] tenant and idempotency key are required' using errcode = '22023';
  end if;
  if not exists (select 1 from public.tenants where id = p_tenant_id and disabled_at is null) then
    raise exception '[AML_FORBIDDEN] Unknown or disabled tenant' using errcode = '42501';
  end if;
  if p_source is null or p_source not in ('api', 'csv') then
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
  if exists (select 1 from jsonb_array_elements(p_rows) r where jsonb_typeof(r) <> 'object') then
    raise exception '[AML_VALIDATION] every row must be an object' using errcode = '22023';
  end if;
  -- One set-based check for repeated external ids (not a per-row scan of an array).
  select btrim(r->>'external_id') into v_dup
  from jsonb_array_elements(p_rows) r
  group by btrim(r->>'external_id') having count(*) > 1 limit 1;
  if v_dup is not null then
    raise exception '[AML_VALIDATION] external_id % appears twice in the batch', v_dup using errcode = '22023';
  end if;

  -- One ingestion at a time per tenant, so replays and external-id checks cannot race.
  perform pg_advisory_xact_lock(hashtextextended('aml_ingest:' || p_tenant_id::text, 0));

  -- The tenant may have been disabled while this call waited for the lock: check again and hold it
  -- before anything is returned, so a disabled tenant never gets a replayed result either.
  perform 1 from public.tenants where id = p_tenant_id and disabled_at is null for share;
  if not found then
    raise exception '[AML_FORBIDDEN] Unknown or disabled tenant' using errcode = '42501';
  end if;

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
    -- Text fields must be JSON strings (or null when optional), amounts strings or numbers: an object or
    -- array would otherwise be stored as its JSON text.
    if exists (select 1 from jsonb_each(v_row) e
               where (e.key in ('external_id', 'ts', 'from_account', 'to_account', 'currency', 'currency_received',
                                'payment_format', 'counterparty_name', 'counterparty_country')
                      and jsonb_typeof(e.value) not in ('string', 'null'))
                  or (e.key in ('amount', 'amount_received') and jsonb_typeof(e.value) not in ('string', 'number', 'null'))) then
      raise exception '[AML_VALIDATION] row %: a field has the wrong JSON type', coalesce(v_row->>'external_id', '?')
        using errcode = '22023';
    end if;
    v_ext := btrim(coalesce(v_row->>'external_id', ''));
    if v_ext = '' or length(v_ext) > 128 then
      raise exception '[AML_VALIDATION] external_id is required (1 to 128 characters)' using errcode = '22023';
    end if;

    -- Validate and canonicalise every field first: a known external id is compared on these values.
    begin
      v_ts := (v_row->>'ts')::timestamptz;
      v_from := btrim(v_row->>'from_account');
      v_to := btrim(v_row->>'to_account');
      v_amount := (v_row->>'amount')::numeric;
      v_currency := v_row->>'currency';
      v_amount_r := nullif(v_row->>'amount_received', '')::numeric;
      v_currency_r := nullif(v_row->>'currency_received', '');
      v_format := nullif(btrim(v_row->>'payment_format'), '');
      v_cp_name := nullif(btrim(v_row->>'counterparty_name'), '');
      v_cp_country := nullif(v_row->>'counterparty_country', '');
    exception when others then
      raise exception '[AML_VALIDATION] row %: %', v_ext, sqlerrm using errcode = '22023';
    end;
    if v_ts is null or not isfinite(v_ts) or v_ts > now() then
      raise exception '[AML_VALIDATION] row %: ts is missing or in the future', v_ext using errcode = '22023';
    end if;
    -- Whole seconds here too (not only in the insert trigger): a known external id must be rejected,
    -- never reported as a conflict, when its ts is invalid.
    if v_ts <> date_trunc('second', v_ts) then
      raise exception '[AML_VALIDATION] row %: ts must have whole seconds', v_ext using errcode = '22023';
    end if;
    if coalesce(length(v_from), 0) not between 1 and 128 or coalesce(length(v_to), 0) not between 1 and 128 then
      raise exception '[AML_VALIDATION] row %: from_account and to_account are required', v_ext using errcode = '22023';
    end if;
    if v_amount is null or v_amount = 'NaN' or v_amount <= 0 or v_amount >= 1e20 or v_amount <> round(v_amount, 4) then
      raise exception '[AML_VALIDATION] row %: amount must be a positive number below 1e20 with at most 4 decimals', v_ext
        using errcode = '22023';
    end if;
    if v_currency is null or v_currency !~ '^[A-Z]{3}$' then
      raise exception '[AML_VALIDATION] row %: currency must be an ISO 4217 code', v_ext using errcode = '22023';
    end if;
    if (v_amount_r is null) <> (v_currency_r is null)
       or (v_amount_r is not null and (v_amount_r = 'NaN' or v_amount_r <= 0 or v_amount_r >= 1e20 or v_amount_r <> round(v_amount_r, 4)
                                       or v_currency_r !~ '^[A-Z]{3}$')) then
      raise exception '[AML_VALIDATION] row %: amount_received and currency_received go together and must be valid', v_ext
        using errcode = '22023';
    end if;
    if v_cp_country is not null and v_cp_country !~ '^[A-Z]{2}$' then
      raise exception '[AML_VALIDATION] row %: counterparty_country must be an ISO 3166 alpha-2 code', v_ext
        using errcode = '22023';
    end if;

    select * into v_old from public.transactions where tenant_id = p_tenant_id and external_id = v_ext;
    if found then
      -- Same external id again: identical content (every stored field) is a harmless duplicate;
      -- anything else is a reported conflict that never overwrites the stored transaction.
      if v_old.ts = v_ts and v_old.from_account = v_from and v_old.to_account = v_to
         and v_old.amount = v_amount and v_old.currency = v_currency
         and v_old.amount_received is not distinct from v_amount_r
         and v_old.currency_received is not distinct from v_currency_r
         and v_old.payment_format is not distinct from v_format
         and v_old.counterparty_name is not distinct from v_cp_name
         and v_old.counterparty_country is not distinct from v_cp_country then
        v_duplicates := v_duplicates || v_ext;
      else
        v_conflicts := v_conflicts || v_ext;
      end if;
      continue;
    end if;

    insert into public.transactions (
      tenant_id, external_id, ts, from_account, to_account, amount, currency, amount_received,
      currency_received, payment_format, counterparty_name, counterparty_country, batch_id
    ) values (
      p_tenant_id, v_ext, v_ts, v_from, v_to, v_amount, v_currency, v_amount_r,
      v_currency_r, v_format, v_cp_name, v_cp_country, v_batch_id
    );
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

alter function public.aml_ingest_batch(uuid, uuid, text, text, jsonb) owner to aml_owner;
revoke all on function public.aml_ingest_batch(uuid, uuid, text, text, jsonb) from public, anon, authenticated, service_role;
grant execute on function public.aml_ingest_batch(uuid, uuid, text, text, jsonb) to service_role;

-- =============================================================================
-- aml-cycle-detection: deferred sanctions screening for large batches
-- Migration: 20261228_aml_deferred_screening.sql
--
-- A batch with more distinct counterparty names than AML_INLINE_SCREEN_MAX_NAMES is stored and scored in
-- the ingest request, but its sanctions screening is queued here and done by a worker
-- (scripts/run_screening.py, run by the hourly detection workflow before detection).
--
-- - batch_screening_queue: one row per deferred batch. A worker claims a row with a lease (token +
--   expiry). Claims use FOR UPDATE SKIP LOCKED, so two workers never hold the same batch; a lease that
--   expires (the worker died) can be claimed again.
-- - aml_screen_commit is unchanged except that it also marks the queued batch done, in the same
--   transaction that stores the alerts and the list versions. The first commit of a batch wins, so a
--   worker whose lease expired cannot record a second screening.
-- - aml_read_screening_status tells a replay or a client whether a batch is screened, pending or neither.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

create table if not exists public.batch_screening_queue (
  batch_id          uuid primary key references public.ingest_batches(id),
  tenant_id         uuid not null references public.tenants(id),
  distinct_names    integer not null check (distinct_names >= 0),
  enqueued_at       timestamptz not null default clock_timestamp(),
  attempts          integer not null default 0 check (attempts >= 0),
  lease_token       uuid,
  lease_owner       text check (lease_owner is null or length(lease_owner) <= 128),
  lease_expires_at  timestamptz,
  last_error        text check (last_error is null or length(last_error) <= 500),
  last_error_at     timestamptz,
  completed_at      timestamptz,
  check ((lease_token is null) = (lease_expires_at is null))
);
-- The worker only ever looks at unfinished rows, oldest first.
create index if not exists batch_screening_queue_pending_idx
  on public.batch_screening_queue (enqueued_at, batch_id) where completed_at is null;
-- The worker reads a batch's stored rows by batch id.
create index if not exists transactions_batch_ext_idx on public.transactions (batch_id, external_id);

alter table public.batch_screening_queue owner to aml_owner;
alter table public.batch_screening_queue enable row level security;
revoke all on table public.batch_screening_queue from public, anon, authenticated, service_role;

-- Queue a stored batch for background screening. Idempotent: a batch already queued keeps its row, and a
-- batch already screened is reported as done and never queued.
create or replace function public.aml_defer_screening(p_tenant_id uuid, p_batch_id uuid, p_distinct_names integer)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_q public.batch_screening_queue%rowtype;
begin
  if p_distinct_names is null or p_distinct_names < 0 then
    raise exception '[AML_VALIDATION] distinct_names must be a non-negative integer' using errcode = '22023';
  end if;
  if not exists (select 1 from public.ingest_batches b join public.tenants t on t.id = b.tenant_id and t.disabled_at is null
                 where b.id = p_batch_id and b.tenant_id = p_tenant_id) then
    raise exception '[AML_NOT_FOUND] batch not found for this tenant' using errcode = 'P0404';
  end if;
  -- Same lock as aml_screen_commit: queueing and committing a batch never interleave.
  perform pg_advisory_xact_lock(hashtextextended('aml_screen:' || p_batch_id::text, 0));
  if exists (select 1 from public.batch_screenings where batch_id = p_batch_id and tenant_id = p_tenant_id) then
    return jsonb_build_object('status', 'done');
  end if;
  insert into public.batch_screening_queue (batch_id, tenant_id, distinct_names)
  values (p_batch_id, p_tenant_id, p_distinct_names)
  on conflict (batch_id) do nothing;
  select * into v_q from public.batch_screening_queue where batch_id = p_batch_id;
  return jsonb_build_object(
    'status', case when v_q.completed_at is null then 'pending' else 'done' end,
    'distinct_names', v_q.distinct_names, 'enqueued_at', v_q.enqueued_at, 'attempts', v_q.attempts);
end;
$$;

-- Claim up to p_limit pending batches for p_lease_seconds. Rows locked by another claim are skipped, and
-- a row whose lease is still running is not claimable, so concurrent workers never get the same batch.
create or replace function public.aml_claim_pending_screening(p_limit integer, p_lease_seconds integer, p_worker text)
returns table (batch_id uuid, tenant_id uuid, lease_token uuid, lease_expires_at timestamptz, attempts integer,
               distinct_names integer, enqueued_at timestamptz)
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if p_limit is null or p_limit not between 1 and 100 then
    raise exception '[AML_VALIDATION] limit must be between 1 and 100' using errcode = '22023';
  end if;
  if p_lease_seconds is null or p_lease_seconds not between 30 and 3600 then
    raise exception '[AML_VALIDATION] lease must be between 30 and 3600 seconds' using errcode = '22023';
  end if;
  if p_worker is not null and length(p_worker) > 128 then
    raise exception '[AML_VALIDATION] worker label is at most 128 characters' using errcode = '22023';
  end if;
  -- A queued batch that has a screening record (committed by an earlier worker) is done.
  update public.batch_screening_queue q
  set completed_at = clock_timestamp(), lease_token = null, lease_expires_at = null, lease_owner = null
  where q.completed_at is null
    and exists (select 1 from public.batch_screenings s where s.batch_id = q.batch_id and s.tenant_id = q.tenant_id);

  return query
  with picked as (
    select q.batch_id
    from public.batch_screening_queue q
    join public.tenants t on t.id = q.tenant_id and t.disabled_at is null
    where q.completed_at is null
      and (q.lease_expires_at is null or q.lease_expires_at <= clock_timestamp())
    order by q.enqueued_at, q.batch_id
    limit p_limit
    for update of q skip locked
  )
  update public.batch_screening_queue q
  set lease_token = gen_random_uuid(),
      lease_expires_at = clock_timestamp() + make_interval(secs => p_lease_seconds),
      lease_owner = p_worker,
      attempts = q.attempts + 1
  from picked
  where q.batch_id = picked.batch_id
  returning q.batch_id, q.tenant_id, q.lease_token, q.lease_expires_at, q.attempts, q.distinct_names, q.enqueued_at;
end;
$$;

-- A worker that failed on a claimed batch records why. The lease is kept until it expires, so the batch is
-- retried by a later run, not in a loop by the same one. Returns false when the lease is no longer held.
create or replace function public.aml_record_screening_failure(p_batch_id uuid, p_lease_token uuid, p_error text)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  update public.batch_screening_queue
  set last_error = left(coalesce(p_error, 'unknown error'), 500), last_error_at = clock_timestamp()
  where batch_id = p_batch_id and lease_token = p_lease_token and completed_at is null;
  return found;
end;
$$;

-- The stored rows of a batch that carry a counterparty name (the rows the batch inserted), paged by
-- external id. The worker screens exactly these rows, as the ingest request would have.
create or replace function public.aml_read_batch_names(p_tenant_id uuid, p_batch_id uuid, p_after text, p_limit integer)
returns table (external_id text, from_account text, counterparty_name text)
language plpgsql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if p_limit is null or p_limit not between 1 and 5000 then
    raise exception '[AML_VALIDATION] limit must be between 1 and 5000' using errcode = '22023';
  end if;
  if not exists (select 1 from public.ingest_batches b join public.tenants t on t.id = b.tenant_id and t.disabled_at is null
                 where b.id = p_batch_id and b.tenant_id = p_tenant_id) then
    raise exception '[AML_NOT_FOUND] batch not found for this tenant' using errcode = 'P0404';
  end if;
  return query
  select x.external_id, x.from_account, x.counterparty_name
  from public.transactions x
  where x.batch_id = p_batch_id and x.tenant_id = p_tenant_id and x.counterparty_name is not null
    and (p_after is null or x.external_id > p_after)
  order by x.external_id
  limit p_limit;
end;
$$;

-- Whether a batch is screened ('done'), queued ('pending') or neither ('unscreened': inline screening has
-- not completed yet; replaying the request completes it).
create or replace function public.aml_read_screening_status(p_tenant_id uuid, p_batch_id uuid)
returns jsonb
language plpgsql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_q public.batch_screening_queue%rowtype;
begin
  if not exists (select 1 from public.ingest_batches b join public.tenants t on t.id = b.tenant_id and t.disabled_at is null
                 where b.id = p_batch_id and b.tenant_id = p_tenant_id) then
    raise exception '[AML_NOT_FOUND] batch not found for this tenant' using errcode = 'P0404';
  end if;
  select * into v_q from public.batch_screening_queue where batch_id = p_batch_id and tenant_id = p_tenant_id;
  if exists (select 1 from public.batch_screenings where batch_id = p_batch_id and tenant_id = p_tenant_id) then
    return jsonb_build_object('status', 'done', 'deferred', v_q.batch_id is not null,
                              'enqueued_at', v_q.enqueued_at, 'completed_at', v_q.completed_at);
  end if;
  if v_q.batch_id is not null then
    return jsonb_build_object('status', 'pending', 'deferred', true, 'distinct_names', v_q.distinct_names,
                              'enqueued_at', v_q.enqueued_at, 'attempts', v_q.attempts);
  end if;
  return jsonb_build_object('status', 'unscreened', 'deferred', false);
end;
$$;

-- aml_screen_commit (20261225) plus: the queued batch, if any, is marked done in the same transaction.
create or replace function public.aml_screen_commit(p_tenant_id uuid, p_batch_id uuid, p_versions jsonb, p_alerts jsonb)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_created jsonb := '[]'::jsonb;
  v_chunk jsonb;
  v_res jsonb;
  v_total integer := coalesce(jsonb_array_length(p_alerts), 0);
  v_i integer := 0;
  v_n integer;
begin
  -- One screening commit per batch at a time.
  perform pg_advisory_xact_lock(hashtextextended('aml_screen:' || p_batch_id::text, 0));
  if exists (select 1 from public.batch_screenings where batch_id = p_batch_id and tenant_id = p_tenant_id) then
    update public.batch_screening_queue
    set completed_at = coalesce(completed_at, clock_timestamp()), lease_token = null, lease_expires_at = null, lease_owner = null
    where batch_id = p_batch_id and tenant_id = p_tenant_id and completed_at is null;
    return jsonb_build_object('already_screened', true, 'created', '[]'::jsonb, 'versions_recorded', 0);
  end if;
  -- aml_upsert_alerts takes at most 5000 alerts per call: commit them in slices, still in this transaction.
  while v_i < v_total loop
    select jsonb_agg(e order by ord) into v_chunk
    from jsonb_array_elements(p_alerts) with ordinality as x(e, ord)
    where ord > v_i and ord <= v_i + 5000;
    v_res := public.aml_upsert_alerts(p_tenant_id, v_chunk);
    v_created := v_created || coalesce(v_res->'created', '[]'::jsonb);
    v_i := v_i + 5000;
  end loop;
  v_n := public.aml_record_screening(p_tenant_id, p_batch_id, p_versions);
  update public.batch_screening_queue
  set completed_at = clock_timestamp(), lease_token = null, lease_expires_at = null, lease_owner = null, last_error = null
  where batch_id = p_batch_id and tenant_id = p_tenant_id and completed_at is null;
  return jsonb_build_object('already_screened', false, 'created', v_created, 'versions_recorded', v_n);
end;
$$;

alter function public.aml_defer_screening(uuid, uuid, integer) owner to aml_owner;
alter function public.aml_claim_pending_screening(integer, integer, text) owner to aml_owner;
alter function public.aml_record_screening_failure(uuid, uuid, text) owner to aml_owner;
alter function public.aml_read_batch_names(uuid, uuid, text, integer) owner to aml_owner;
alter function public.aml_read_screening_status(uuid, uuid) owner to aml_owner;
alter function public.aml_screen_commit(uuid, uuid, jsonb, jsonb) owner to aml_owner;

revoke all on function
  public.aml_defer_screening(uuid, uuid, integer),
  public.aml_claim_pending_screening(integer, integer, text),
  public.aml_record_screening_failure(uuid, uuid, text),
  public.aml_read_batch_names(uuid, uuid, text, integer),
  public.aml_read_screening_status(uuid, uuid),
  public.aml_screen_commit(uuid, uuid, jsonb, jsonb)
from public, anon, authenticated, service_role;

grant execute on function
  public.aml_defer_screening(uuid, uuid, integer),
  public.aml_claim_pending_screening(integer, integer, text),
  public.aml_record_screening_failure(uuid, uuid, text),
  public.aml_read_batch_names(uuid, uuid, text, integer),
  public.aml_read_screening_status(uuid, uuid),
  public.aml_screen_commit(uuid, uuid, jsonb, jsonb)
to service_role;

-- =============================================================================
-- aml-cycle-detection: alert evidence and screening-record checks (AML T1 follow-up)
-- Migration: 20261229_aml_evidence_checks.sql
--
-- - aml_upsert_alerts: dedupe_key, account and tx_external_ids must be JSON strings (they were stored as
--   JSON text whatever their type); a sanctions alert needs its list, entry id, listed, matched and
--   screened names, and a score between 0 and 1.
-- - aml_record_screening: a list version needs a label and a finite fetched_at that is not in the future;
--   recording a batch again with other counts is [AML_CONFLICT] instead of a silent success.
-- What the API and the workers already send passes unchanged. Stored rows are not touched.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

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
    else
      v_created := v_created || v_id;
    end if;
    v_id := null;
  end loop;
  return jsonb_build_object('created', to_jsonb(v_created), 'existing', v_existing);
end;
$$;

create or replace function public.aml_record_screening(p_tenant_id uuid, p_batch_id uuid, p_versions jsonb)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_v jsonb;
  v_version_id uuid;
  v_names integer;
  v_hits integer;
  v_fetched_at timestamptz;
  v_old public.batch_screenings%rowtype;
  v_n integer := 0;
begin
  if not exists (select 1 from public.ingest_batches b join public.tenants t on t.id = b.tenant_id and t.disabled_at is null
                 where b.id = p_batch_id and b.tenant_id = p_tenant_id) then
    raise exception '[AML_NOT_FOUND] batch not found for this tenant' using errcode = 'P0404';
  end if;
  if p_versions is null or jsonb_typeof(p_versions) <> 'array' or jsonb_array_length(p_versions) = 0 then
    raise exception '[AML_VALIDATION] versions must be a non-empty array' using errcode = '22023';
  end if;
  if jsonb_array_length(p_versions) > 20 then
    raise exception '[AML_VALIDATION] at most 20 list versions per batch' using errcode = '22023';
  end if;
  for v_v in select value from jsonb_array_elements(p_versions) order by value->>'list' loop
    if jsonb_typeof(v_v) <> 'object' or coalesce(jsonb_typeof(v_v->'version'), 'null') <> 'string'
       or v_v->>'version' !~ '\S' or length(v_v->>'version') > 120 then
      raise exception '[AML_VALIDATION] a list version needs a version label (1 to 120 characters)' using errcode = '22023';
    end if;
    begin
      v_fetched_at := (v_v->>'fetched_at')::timestamptz;
      v_names := (v_v->>'names_screened')::integer;
      v_hits := (v_v->>'hits')::integer;
    exception when others then
      raise exception '[AML_VALIDATION] screening version %: %', v_v->>'list', sqlerrm using errcode = '22023';
    end;
    -- The audit trail must never say that a list was fetched after it screened the batch.
    if v_fetched_at is null or not isfinite(v_fetched_at) or v_fetched_at > now() then
      raise exception '[AML_VALIDATION] screening version %: fetched_at is missing, infinite or in the future', v_v->>'list'
        using errcode = '22023';
    end if;
    begin
      insert into public.sanctions_list_versions (list, version, sha256, entry_count, fetched_at)
      values (v_v->>'list', v_v->>'version', v_v->>'sha256', (v_v->>'entry_count')::integer, v_fetched_at)
      on conflict (list, sha256) do nothing;
      select id into v_version_id from public.sanctions_list_versions
      where list = v_v->>'list' and sha256 = v_v->>'sha256';
      insert into public.batch_screenings (batch_id, tenant_id, list_version_id, names_screened, hits)
      values (p_batch_id, p_tenant_id, v_version_id, v_names, v_hits)
      on conflict (batch_id, list_version_id) do nothing;
    exception
      when not_null_violation or check_violation or invalid_text_representation or numeric_value_out_of_range then
        raise exception '[AML_VALIDATION] screening version %: %', v_v->>'list', sqlerrm using errcode = '22023';
    end;
    -- Recording the same counts again is a harmless replay; other counts never pass as recorded.
    select * into v_old from public.batch_screenings where batch_id = p_batch_id and list_version_id = v_version_id;
    if v_old.names_screened <> v_names or v_old.hits <> v_hits then
      raise exception '[AML_CONFLICT] batch was already screened with % using other counts', v_v->>'list' using errcode = 'P0409';
    end if;
    v_n := v_n + 1;
  end loop;
  return v_n;
end;
$$;

alter function public.aml_upsert_alerts(uuid, jsonb) owner to aml_owner;
alter function public.aml_record_screening(uuid, uuid, jsonb) owner to aml_owner;

revoke all on function
  public.aml_upsert_alerts(uuid, jsonb),
  public.aml_record_screening(uuid, uuid, jsonb)
from public, anon, authenticated, service_role;

grant execute on function
  public.aml_upsert_alerts(uuid, jsonb),
  public.aml_record_screening(uuid, uuid, jsonb)
to service_role;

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

-- =============================================================================
-- aml-cycle-detection: find transactions that arrived after their detection window had passed
-- Migration: 20261231_aml_late_transactions.sql
--
-- The hourly sweep reads transactions by ts in the trailing window, so a row sent late or backfilled was never
-- seen by a typology detector. aml_late_transaction_days returns the UTC days (newest first) holding rows that
-- were received since the tenant's last successful run but are older than p_older_than; the worker sweeps a
-- window around each of those days.
--
-- Received since: the as_of of the last successful run minus one hour, because received_at is stamped before the
-- ingest commits, so a run can miss rows that were being stored. Without an earlier run: p_first_run_since.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

create index if not exists transactions_tenant_received_idx on public.transactions (tenant_id, received_at);

create or replace function public.aml_late_transaction_days(
  p_tenant_id uuid, p_received_by timestamptz, p_older_than timestamptz, p_first_run_since timestamptz, p_limit integer
)
returns table (day_start timestamptz, late_rows bigint, total_days bigint)
language plpgsql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_since timestamptz;
begin
  if p_tenant_id is null or p_received_by is null or p_older_than is null or p_first_run_since is null
     or not isfinite(p_received_by) or not isfinite(p_older_than) or not isfinite(p_first_run_since) then
    raise exception '[AML_VALIDATION] tenant and finite timestamps are required' using errcode = '22023';
  end if;
  select max(r.as_of) - interval '1 hour' into v_since
  from public.aml_detection_runs r
  where r.tenant_id = p_tenant_id and r.status = 'ok' and r.as_of < p_received_by;
  return query
  select date_trunc('day', t.ts, 'UTC'), count(*), count(*) over ()
  from public.transactions t
  join public.tenants tn on tn.id = t.tenant_id and tn.disabled_at is null
  where t.tenant_id = p_tenant_id
    and t.received_at > coalesce(v_since, p_first_run_since) and t.received_at <= p_received_by
    and t.ts < p_older_than
  group by 1
  order by 1 desc
  limit least(greatest(coalesce(p_limit, 31), 1), 366);
end;
$$;

alter function public.aml_late_transaction_days(uuid, timestamptz, timestamptz, timestamptz, integer) owner to aml_owner;
revoke all on function public.aml_late_transaction_days(uuid, timestamptz, timestamptz, timestamptz, integer)
  from public, anon, authenticated, service_role;
grant execute on function public.aml_late_transaction_days(uuid, timestamptz, timestamptz, timestamptz, integer)
  to service_role;

-- =============================================================================
-- aml-cycle-detection: make failing scheduled starts visible
-- Migration: 20270101_aml_job_health.sql
--
-- pg_cron starts the GitHub workflows through pg_net, which is asynchronous: cron.job_run_details says
-- "succeeded" even when GitHub answers 401 because the token expired.
--
-- - aml_workflow_dispatches: one row per start request. ops/aml_schedules.sql writes it and later copies the
--   HTTP status from net._http_response (pg_net keeps responses for a few hours only).
-- - aml_read_job_health(): 'ok', 'warning' or 'failing', with the reasons. Read by GET /api/v1/health/jobs and
--   by scripts/check_job_health.py at the end of the hourly workflow. It holds no tenant data and no secrets.
-- - aml_claim_pending_screening: after 5 failed attempts a batch is retried once a day instead of every hour,
--   so one bad batch no longer fails every hourly run. It is never dropped, and the health check names it.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

create table if not exists public.aml_workflow_dispatches (
  id                bigint generated always as identity primary key,
  workflow          text not null check (workflow in ('detection.yml', 'sanctions_refresh.yml')),
  request_id        bigint not null,
  requested_at      timestamptz not null default clock_timestamp(),
  checked_at        timestamptz,
  status_code       integer,
  error             text check (error is null or length(error) <= 500),
  token_expires_at  timestamptz
);
create index if not exists aml_workflow_dispatches_idx on public.aml_workflow_dispatches (workflow, requested_at desc);

alter table public.aml_workflow_dispatches owner to aml_owner;
alter table public.aml_workflow_dispatches enable row level security;
revoke all on table public.aml_workflow_dispatches from public, anon, authenticated, service_role;
revoke all on sequence public.aml_workflow_dispatches_id_seq from public, anon, authenticated, service_role;

create or replace function public.aml_read_job_health()
returns jsonb
language plpgsql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_failing text[] := '{}';
  v_warning text[] := '{}';
  v_jobs jsonb := '[]'::jsonb;
  v_job record;
  v_last public.aml_workflow_dispatches%rowtype;
  v_requested timestamptz;
  v_expires timestamptz;
  v_stuck integer;
begin
  for v_job in select * from (values ('detection.yml', interval '2 hours'), ('sanctions_refresh.yml', interval '26 hours'))
               as j(workflow, max_age) loop
    select max(requested_at) into v_requested from public.aml_workflow_dispatches where workflow = v_job.workflow;
    v_last := null;
    select * into v_last from public.aml_workflow_dispatches
    where workflow = v_job.workflow and checked_at is not null order by requested_at desc limit 1;
    if v_requested is null then
      v_warning := v_warning || format('%s: no start recorded yet', v_job.workflow);
    elsif v_requested < now() - v_job.max_age then
      v_failing := v_failing || format('%s: pg_cron has not requested a start since %s UTC', v_job.workflow,
                                       to_char(v_requested at time zone 'UTC', 'YYYY-MM-DD HH24:MI'));
    elsif v_last.id is not null and v_last.status_code is distinct from 204 and v_last.status_code is distinct from 200 then
      v_failing := v_failing || format('%s: GitHub refused the last start (%s)', v_job.workflow,
                                       coalesce('HTTP ' || v_last.status_code, v_last.error, 'no response'));
    end if;
    v_jobs := v_jobs || jsonb_build_object('workflow', v_job.workflow, 'last_requested_at', v_requested,
      'last_checked_at', v_last.checked_at, 'last_status_code', v_last.status_code, 'last_error', v_last.error);
  end loop;
  select d.token_expires_at into v_expires from public.aml_workflow_dispatches d
  where d.token_expires_at is not null order by d.requested_at desc limit 1;
  if v_expires < now() + interval '14 days' then
    v_warning := v_warning || format('the GitHub token expires on %s', to_char(v_expires at time zone 'UTC', 'YYYY-MM-DD'));
  end if;
  select count(*) into v_stuck from public.batch_screening_queue where completed_at is null and attempts >= 5;
  if v_stuck > 0 then
    -- A warning: the daily retry already turns one workflow run a day red.
    v_warning := v_warning || format('%s queued batch(es) are still not screened after 5 or more attempts', v_stuck);
  end if;
  return jsonb_build_object(
    'status', case when cardinality(v_failing) > 0 then 'failing' when cardinality(v_warning) > 0 then 'warning' else 'ok' end,
    'failing', to_jsonb(v_failing), 'warnings', to_jsonb(v_warning), 'jobs', v_jobs, 'token_expires_at', v_expires);
end;
$$;

create or replace function public.aml_claim_pending_screening(p_limit integer, p_lease_seconds integer, p_worker text)
returns table (batch_id uuid, tenant_id uuid, lease_token uuid, lease_expires_at timestamptz, attempts integer,
               distinct_names integer, enqueued_at timestamptz)
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if p_limit is null or p_limit not between 1 and 100 then
    raise exception '[AML_VALIDATION] limit must be between 1 and 100' using errcode = '22023';
  end if;
  if p_lease_seconds is null or p_lease_seconds not between 30 and 3600 then
    raise exception '[AML_VALIDATION] lease must be between 30 and 3600 seconds' using errcode = '22023';
  end if;
  if p_worker is not null and length(p_worker) > 128 then
    raise exception '[AML_VALIDATION] worker label is at most 128 characters' using errcode = '22023';
  end if;
  -- A queued batch that has a screening record (committed by an earlier worker) is done.
  update public.batch_screening_queue q
  set completed_at = clock_timestamp(), lease_token = null, lease_expires_at = null, lease_owner = null
  where q.completed_at is null
    and exists (select 1 from public.batch_screenings s where s.batch_id = q.batch_id and s.tenant_id = q.tenant_id);

  return query
  with picked as (
    select q.batch_id
    from public.batch_screening_queue q
    join public.tenants t on t.id = q.tenant_id and t.disabled_at is null
    where q.completed_at is null
      and (q.lease_expires_at is null or q.lease_expires_at <= clock_timestamp())
      and (q.attempts < 5 or q.lease_expires_at is null or q.lease_expires_at <= clock_timestamp() - interval '23 hours')
    order by q.enqueued_at, q.batch_id
    limit p_limit
    for update of q skip locked
  )
  update public.batch_screening_queue q
  set lease_token = gen_random_uuid(),
      lease_expires_at = clock_timestamp() + make_interval(secs => p_lease_seconds),
      lease_owner = p_worker,
      attempts = q.attempts + 1
  from picked
  where q.batch_id = picked.batch_id
  returning q.batch_id, q.tenant_id, q.lease_token, q.lease_expires_at, q.attempts, q.distinct_names, q.enqueued_at;
end;
$$;

alter function public.aml_read_job_health() owner to aml_owner;
alter function public.aml_claim_pending_screening(integer, integer, text) owner to aml_owner;
revoke all on function public.aml_read_job_health(), public.aml_claim_pending_screening(integer, integer, text)
  from public, anon, authenticated, service_role;
grant execute on function public.aml_read_job_health(), public.aml_claim_pending_screening(integer, integer, text)
  to service_role;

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
