-- On-time start of the scheduled GitHub workflows from Supabase pg_cron. See docs/MONITORING.md. Safe to re-run.
-- Needs migration 20270101_aml_job_health.sql (table public.aml_workflow_dispatches) first.
-- The GitHub token is read from Supabase Vault (name: github_aml_dispatch_token), never stored here.

CREATE EXTENSION IF NOT EXISTS pg_cron;
CREATE EXTENSION IF NOT EXISTS pg_net;

CREATE SCHEMA IF NOT EXISTS ops;
REVOKE ALL ON SCHEMA ops FROM PUBLIC;

CREATE OR REPLACE FUNCTION ops.dispatch_aml_workflow(p_file text)
RETURNS bigint
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $fn$
DECLARE
    v_token text;
    v_request bigint;
BEGIN
    IF p_file NOT IN ('detection.yml', 'sanctions_refresh.yml') THEN
        RAISE EXCEPTION 'workflow % is not schedulable', p_file;
    END IF;
    SELECT decrypted_secret INTO v_token FROM vault.decrypted_secrets WHERE name = 'github_aml_dispatch_token';
    IF v_token IS NULL THEN
        RAISE EXCEPTION 'Vault secret github_aml_dispatch_token is missing'; -- shows as failed in cron.job_run_details
    END IF;
    SELECT net.http_post(
        url := 'https://api.github.com/repos/DucPhu-802911/aml-cycle-detection/actions/workflows/' || p_file || '/dispatches',
        body := '{"ref": "main"}'::jsonb,
        headers := jsonb_build_object(
            'Content-Type', 'application/json',
            'Accept', 'application/vnd.github+json',
            'User-Agent', 'supabase-pg-cron',
            'Authorization', 'Bearer ' || v_token),
        timeout_milliseconds := 15000
    ) INTO v_request;
    INSERT INTO public.aml_workflow_dispatches (workflow, request_id) VALUES (p_file, v_request);
    RETURN v_request;
END
$fn$;
REVOKE ALL ON FUNCTION ops.dispatch_aml_workflow(text) FROM PUBLIC;

-- net.http_post only queues the request. This copies GitHub's answer next to the request, where
-- public.aml_read_job_health() reports it, and drops history that is no longer useful.
CREATE OR REPLACE FUNCTION ops.check_aml_dispatches()
RETURNS integer
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $fn$
DECLARE
    v_row record;
    v_expires timestamptz;
    v_n integer := 0;
BEGIN
    FOR v_row IN
        SELECT d.id, d.requested_at, r.id AS response_id, r.status_code, r.error_msg, r.timed_out, r.headers
        FROM public.aml_workflow_dispatches d
        LEFT JOIN net._http_response r ON r.id = d.request_id AND r.created >= d.requested_at - interval '1 minute'
        WHERE d.checked_at IS NULL
    LOOP
        -- Still in flight: look again next time.
        CONTINUE WHEN v_row.response_id IS NULL AND v_row.requested_at > now() - interval '10 minutes';
        BEGIN  -- GitHub sends the expiry date of the token with every answer
            SELECT value::timestamptz INTO v_expires FROM jsonb_each_text(v_row.headers)
            WHERE lower(key) = 'github-authentication-token-expiration';
        EXCEPTION WHEN OTHERS THEN
            v_expires := NULL;
        END;
        UPDATE public.aml_workflow_dispatches
        SET checked_at = clock_timestamp(), status_code = v_row.status_code, token_expires_at = v_expires,
            error = CASE WHEN v_row.response_id IS NULL THEN 'no response recorded'
                         WHEN v_row.timed_out THEN 'timed out' ELSE left(v_row.error_msg, 500) END
        WHERE id = v_row.id;
        v_n := v_n + 1;
    END LOOP;
    DELETE FROM public.aml_workflow_dispatches WHERE requested_at < now() - interval '90 days';
    DELETE FROM cron.job_run_details WHERE end_time < now() - interval '30 days';
    RETURN v_n;
END
$fn$;
REVOKE ALL ON FUNCTION ops.check_aml_dispatches() FROM PUBLIC;

-- Times are UTC and match the backstop schedules in .github/workflows (checked by tests/test_on_time_schedules.py).
SELECT cron.schedule('aml-detection', '0 * * * *', $$SELECT ops.dispatch_aml_workflow('detection.yml')$$);
SELECT cron.schedule('aml-sanctions-refresh', '0 3 * * *', $$SELECT ops.dispatch_aml_workflow('sanctions_refresh.yml')$$);
SELECT cron.schedule('aml-dispatch-check', '5,20,35,50 * * * *', $$SELECT ops.check_aml_dispatches()$$);
