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

alter function public.aml_screen_commit(uuid, uuid, jsonb, jsonb) owner to aml_owner;
revoke all on function public.aml_screen_commit(uuid, uuid, jsonb, jsonb) from public, anon, authenticated, service_role;
grant execute on function public.aml_screen_commit(uuid, uuid, jsonb, jsonb) to service_role;
