-- =============================================================================
-- aml-cycle-detection: service reads and onboarding (AML T3)
-- Migration: 20261222_aml_service_reads.sql
--
-- - aml_read_account_history: the stored transactions touching a set of accounts in a time window.
--   The ingest API feeds them to the transaction model as history, so features at each new
--   transaction use only that tenant's earlier activity.
-- - aml_create_tenant, aml_create_api_key, aml_add_member: onboarding operations run by the operator
--   with the service-role key. Keys arrive already hashed; the plain key never reaches the database.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

create index if not exists transactions_tenant_ts_from_idx on public.transactions (tenant_id, ts, from_account);

create or replace function public.aml_read_account_history(
  p_tenant_id uuid, p_accounts text[], p_since timestamptz, p_until timestamptz, p_limit integer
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
begin
  if p_tenant_id is null or p_since is null or p_until is null or p_until < p_since then
    raise exception '[AML_VALIDATION] tenant and an ordered time window are required' using errcode = '22023';
  end if;
  if p_accounts is null or cardinality(p_accounts) = 0 or cardinality(p_accounts) > 20000 then
    raise exception '[AML_VALIDATION] 1 to 20000 accounts are required' using errcode = '22023';
  end if;
  if p_until - p_since > interval '31 days' then
    raise exception '[AML_VALIDATION] the history window is at most 31 days' using errcode = '22023';
  end if;
  return query
  select t.external_id, t.ts, t.from_account, t.to_account, t.amount, t.currency,
         t.amount_received, t.currency_received, t.payment_format
  from public.transactions t
  join public.tenants tn on tn.id = t.tenant_id and tn.disabled_at is null
  where t.tenant_id = p_tenant_id
    and t.ts >= p_since and t.ts <= p_until
    and (t.from_account = any (p_accounts) or t.to_account = any (p_accounts))
  order by t.ts, t.external_id
  limit least(greatest(coalesce(p_limit, 50000), 1), 50000);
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

alter function public.aml_read_account_history(uuid, text[], timestamptz, timestamptz, integer) owner to aml_owner;
alter function public.aml_create_tenant(text, text) owner to aml_owner;
alter function public.aml_create_api_key(uuid, text, text, text) owner to aml_owner;
alter function public.aml_add_member(uuid, uuid, text) owner to aml_owner;

revoke all on function
  public.aml_read_account_history(uuid, text[], timestamptz, timestamptz, integer),
  public.aml_create_tenant(text, text),
  public.aml_create_api_key(uuid, text, text, text),
  public.aml_add_member(uuid, uuid, text)
from public, anon, authenticated, service_role;

grant execute on function
  public.aml_read_account_history(uuid, text[], timestamptz, timestamptz, integer),
  public.aml_create_tenant(text, text),
  public.aml_create_api_key(uuid, text, text, text),
  public.aml_add_member(uuid, uuid, text)
to service_role;
