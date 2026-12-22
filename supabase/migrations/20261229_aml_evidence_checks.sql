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
