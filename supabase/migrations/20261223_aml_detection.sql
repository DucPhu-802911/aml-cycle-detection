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
