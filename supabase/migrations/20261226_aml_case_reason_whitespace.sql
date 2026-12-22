-- =============================================================================
-- aml-cycle-detection: case reasons and notes ignore all surrounding whitespace (AML T5 follow-up)
-- Migration: 20261226_aml_case_reason_whitespace.sql
--
-- btrim() only strips spaces, so a reason of tabs and line breaks passed the 10-character check in
-- aml_case_propose / aml_case_review, and a note of line breaks passed aml_case_note. The checks now
-- strip every leading and trailing whitespace character (regex \s: space, tab, line feed, carriage
-- return, vertical tab, form feed), matching the API's str.strip() check. Stored text is unchanged.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

create or replace function public.aml_case_note(
  p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_note text, p_expected_revision integer
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
  v_case public.cases%rowtype;
begin
  if p_note is null or length(regexp_replace(p_note, '^\s+|\s+$', '', 'g')) = 0 or length(p_note) > 4000 then
    raise exception '[AML_VALIDATION] a note holds 1 to 4000 characters' using errcode = '22023';
  end if;
  -- A note changes what a reviewer must have read: it bumps the revision like every other case write.
  v_case := public.aml_lock_case(p_tenant_id, p_case_id, p_expected_revision);
  update public.cases set revision = revision + 1 where id = p_case_id;
  perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'note',
    jsonb_build_object('note', p_note));
  return v_case.revision + 1;
end;
$$;

create or replace function public.aml_case_propose(
  p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_decision text, p_reason text, p_expected_revision integer
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
  v_case public.cases%rowtype := public.aml_lock_case(p_tenant_id, p_case_id, p_expected_revision);
begin
  if v_case.status <> 'open' then
    raise exception '[AML_CONFLICT] only an open case can be proposed for review' using errcode = 'P0409';
  end if;
  if p_decision is null or p_decision not in ('str_filed', 'no_action') then
    raise exception '[AML_VALIDATION] decision must be str_filed or no_action' using errcode = '22023';
  end if;
  if p_reason is null or length(regexp_replace(p_reason, '^\s+|\s+$', '', 'g')) < 10 then
    raise exception '[AML_VALIDATION] a proposal needs a reason (at least 10 characters)' using errcode = '22023';
  end if;
  update public.cases
  set status = 'under_review', proposed_decision = p_decision, proposed_by = p_actor_id,
      proposal_reason = p_reason, revision = revision + 1
  where id = p_case_id;
  perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'decision_proposed',
    jsonb_build_object('decision', p_decision, 'reason', p_reason));
  return v_case.revision + 1;
end;
$$;

create or replace function public.aml_case_review(
  p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_action text, p_reason text, p_expected_revision integer
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['reviewer', 'admin']);
  v_case public.cases%rowtype := public.aml_lock_case(p_tenant_id, p_case_id, p_expected_revision);
begin
  if v_case.status <> 'under_review' then
    raise exception '[AML_CONFLICT] only a case under review can be reviewed' using errcode = 'P0409';
  end if;
  -- Four eyes: whoever proposed the decision can never approve or return it.
  if v_case.proposed_by = p_actor_id then
    raise exception '[AML_FORBIDDEN] the reviewer must differ from the analyst who proposed the decision'
      using errcode = '42501';
  end if;
  if p_reason is null or length(regexp_replace(p_reason, '^\s+|\s+$', '', 'g')) < 10 then
    raise exception '[AML_VALIDATION] a review needs a reason (at least 10 characters)' using errcode = '22023';
  end if;
  if p_action = 'approve' then
    update public.cases
    set status = 'closed', decision = v_case.proposed_decision, decided_by = p_actor_id,
        decision_reason = p_reason, closed_at = now(), revision = revision + 1
    where id = p_case_id;
    update public.alerts set status = 'closed'
    where id in (select alert_id from public.case_alerts where case_id = p_case_id);
    perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'case_closed',
      jsonb_build_object('decision', v_case.proposed_decision, 'reason', p_reason));
  elsif p_action = 'return' then
    update public.cases
    set status = 'open', proposed_decision = null, proposed_by = null, proposal_reason = null,
        revision = revision + 1
    where id = p_case_id;
    perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'proposal_returned',
      jsonb_build_object('reason', p_reason));
  else
    raise exception '[AML_VALIDATION] action must be approve or return' using errcode = '22023';
  end if;
  return v_case.revision + 1;
end;
$$;

alter function public.aml_case_note(uuid, uuid, uuid, text, integer) owner to aml_owner;
alter function public.aml_case_propose(uuid, uuid, uuid, text, text, integer) owner to aml_owner;
alter function public.aml_case_review(uuid, uuid, uuid, text, text, integer) owner to aml_owner;

revoke all on function
  public.aml_case_note(uuid, uuid, uuid, text, integer),
  public.aml_case_propose(uuid, uuid, uuid, text, text, integer),
  public.aml_case_review(uuid, uuid, uuid, text, text, integer)
from public, anon, authenticated, service_role;

grant execute on function
  public.aml_case_note(uuid, uuid, uuid, text, integer),
  public.aml_case_propose(uuid, uuid, uuid, text, text, integer),
  public.aml_case_review(uuid, uuid, uuid, text, text, integer)
to service_role;
