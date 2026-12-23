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
