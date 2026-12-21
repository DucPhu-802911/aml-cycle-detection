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
