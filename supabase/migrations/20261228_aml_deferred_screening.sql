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
