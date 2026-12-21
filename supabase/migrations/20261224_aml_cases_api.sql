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
