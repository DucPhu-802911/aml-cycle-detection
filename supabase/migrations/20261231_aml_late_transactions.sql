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
