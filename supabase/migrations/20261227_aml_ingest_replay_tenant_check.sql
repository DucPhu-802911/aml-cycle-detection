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
