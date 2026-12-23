"""ops/aml_schedules.sql and aml_read_job_health on PostgreSQL 16, with stand-ins for pg_cron, pg_net and Vault."""
from __future__ import annotations

from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient  # noqa: E402

from api.aml_service.repo import PsycopgRepo, set_repo  # noqa: E402
from api.main import app  # noqa: E402

OPS_SQL = (Path(__file__).resolve().parents[2] / "ops" / "aml_schedules.sql").read_text(encoding="utf-8")
STAND_INS = """
create schema net; create schema vault; create schema cron;
create table vault.decrypted_secrets (name text, decrypted_secret text);
insert into vault.decrypted_secrets values ('github_aml_dispatch_token', 'not-a-real-token');
create sequence net.request_id;
create function net.http_post(url text, body jsonb, headers jsonb, timeout_milliseconds integer) returns bigint
  language sql as $$ select nextval('net.request_id') $$;
create unlogged table net._http_response (id bigint, status_code integer, content_type text, headers jsonb, content text,
  timed_out boolean, error_msg text, created timestamptz not null default now());
create table cron.job_run_details (runid bigint, end_time timestamptz);
create function cron.schedule(text, text, text) returns bigint language sql as $$ select 1::bigint $$;
"""


@pytest.fixture()
def jobs(pg_db):
    admin = psycopg.connect(pg_db, autocommit=True)
    admin.execute(STAND_INS)
    sql = "\n".join(line for line in OPS_SQL.splitlines() if not line.startswith("CREATE EXTENSION"))
    admin.execute(sql)
    admin.execute(sql)  # safe to re-run
    repo = PsycopgRepo(pg_db)
    set_repo(repo)

    def dispatch(workflow, status=None, *, expires=None, error=None, answered=True):
        rid = admin.execute("select ops.dispatch_aml_workflow(%s)", (workflow,)).fetchone()[0]
        if answered:
            headers = f'{{"github-authentication-token-expiration": "{expires}"}}' if expires else "{}"
            admin.execute("insert into net._http_response (id, status_code, headers, timed_out, error_msg) values (%s, %s, %s, %s, %s)",
                          (rid, status, headers, error is not None, error))
        admin.execute("select ops.check_aml_dispatches()")

    with TestClient(app) as client:
        yield admin, dispatch, lambda: client.get("/api/v1/health/jobs")
    set_repo(None)
    repo.close()
    admin.close()


def test_a_refused_start_is_visible_and_recovers(jobs):
    admin, dispatch, health = jobs
    assert (health().status_code, health().json()["status"]) == (200, "warning")  # nothing recorded yet
    dispatch("detection.yml", 204)
    dispatch("sanctions_refresh.yml", 204)
    assert (health().status_code, health().json()["status"]) == (200, "ok")
    dispatch("detection.yml", 401)
    r = health()
    assert r.status_code == 503 and r.json()["failing"] == ["detection.yml: GitHub refused the last start (HTTP 401)"]
    assert "token" not in r.text.replace("token_expires_at", "")
    dispatch("detection.yml", 204)
    assert health().json()["status"] == "ok"


def test_a_missing_answer_and_a_stopped_schedule_are_failures(jobs):
    admin, dispatch, health = jobs
    dispatch("sanctions_refresh.yml", 204)
    dispatch("detection.yml", answered=False)
    assert health().json()["jobs"][0]["last_checked_at"] is None  # in flight: not judged yet
    admin.execute("update aml_workflow_dispatches set requested_at = requested_at - interval '11 minutes'")
    admin.execute("select ops.check_aml_dispatches()")
    assert "no response recorded" in health().json()["failing"][0]
    dispatch("detection.yml", None, error="Couldn't resolve host")
    assert health().status_code == 503
    dispatch("detection.yml", 204)
    admin.execute("update aml_workflow_dispatches set requested_at = requested_at - interval '3 hours'")
    assert "has not requested a start" in health().json()["failing"][0]


def test_the_token_expiry_is_announced_two_weeks_ahead(jobs):
    admin, dispatch, health = jobs
    dispatch("sanctions_refresh.yml", 204)
    soon, later = (admin.execute("select to_char((now() + %s::interval) at time zone 'UTC', 'YYYY-MM-DD HH24:MI:SS') || ' UTC'",
                                 (i,)).fetchone()[0] for i in ("10 days", "40 days"))
    dispatch("detection.yml", 204, expires=soon)
    assert health().json()["warnings"] == [f"the GitHub token expires on {soon[:10]}"]
    dispatch("detection.yml", 204, expires=later)
    assert health().json()["status"] == "ok"
    dispatch("detection.yml", 204, expires="soon-ish")  # an unreadable date never breaks the check
    assert health().json()["status"] == "ok"


def test_the_check_script_fails_the_workflow_only_when_jobs_are_failing(jobs, pg_db, monkeypatch, capsys):
    from scripts.check_job_health import main

    admin, dispatch, _ = jobs
    monkeypatch.delenv("AML_SUPABASE_URL", raising=False)
    monkeypatch.setenv("AML_DATABASE_URL", pg_db)
    assert main() == 0 and "::warning::" in capsys.readouterr().out
    dispatch("detection.yml", 401)
    assert main() == 1 and "::error::detection.yml: GitHub refused" in capsys.readouterr().out


def test_an_old_sanctions_snapshot_is_a_warning_never_a_failure(jobs, monkeypatch):
    from api.aml_service import screening

    _, dispatch, health = jobs
    dispatch("detection.yml", 204)
    dispatch("sanctions_refresh.yml", 204)
    monkeypatch.setattr(screening, "snapshot_age_warning", lambda *_: "the lists are old")
    assert (health().status_code, health().json()["status"], health().json()["warnings"]) == (200, "warning", ["the lists are old"])
    dispatch("detection.yml", 401)
    assert (health().status_code, health().json()["status"]) == (503, "failing")


def test_old_history_is_purged(jobs):
    admin, dispatch, _ = jobs
    dispatch("detection.yml", 204)
    admin.execute("update aml_workflow_dispatches set requested_at = now() - interval '91 days'")
    admin.execute("insert into cron.job_run_details values (1, now() - interval '31 days'), (2, now())")
    admin.execute("select ops.check_aml_dispatches()")
    assert admin.execute("select count(*) from aml_workflow_dispatches").fetchone()[0] == 0
    assert admin.execute("select array_agg(runid) from cron.job_run_details").fetchone()[0] == [2]


def test_a_batch_that_keeps_failing_is_retried_daily_and_reported(jobs):
    admin, dispatch, health = jobs
    tenant = admin.execute("insert into tenants (name) values ('stuck') returning id").fetchone()[0]
    batch = admin.execute("insert into ingest_batches (tenant_id, idempotency_key, payload_sha256, source, row_count, result) "
                          "values (%s, gen_random_uuid(), repeat('0', 64), 'api', 1, '{}') returning id", (tenant,)).fetchone()[0]
    admin.execute("insert into batch_screening_queue (batch_id, tenant_id, distinct_names) values (%s, %s, 1)", (batch, tenant))

    def claim(expired_for):
        admin.execute("update batch_screening_queue set lease_expires_at = now() - %s::interval where lease_token is not null", (expired_for,))
        return len(admin.execute("select * from aml_claim_pending_screening(1, 60, 'w')").fetchall())

    assert [claim("1 minute") for _ in range(6)] == [1, 1, 1, 1, 1, 0]
    assert "not screened after 5 or more attempts" in health().json()["warnings"][-1]
    assert claim("22 hours") == 0 and claim("24 hours") == 1
