"""End-to-end PostgreSQL 16 tests for continuous typology detection.

Covers:
  - End-to-end run_for_tenant against PostgreSQL 16 via PsycopgRepo (as service_role)
  - Point-in-time cutoff: a transaction received after as_of is not read or used
  - Idempotent re-runs over identical and shifted overlapping windows: zero duplicate alerts
  - Multi-tenant isolation and active-tenant sweep via run_all_tenants
  - CLI scripts/run_detection.py execution against the disposable test DB
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from aml_detection import DetectionConfig, PsycopgRepo, run_all_tenants, run_for_tenant
from scripts.run_detection import main as cli_main
from tests.db.conftest import pg_admin_url, pg_db  # noqa: F401 (pytest fixtures)

psycopg = pytest.importorskip("psycopg")


def _sha(payload: object) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _create_tenant(admin_conn, name: str) -> str:
    return str(admin_conn.execute("insert into tenants (name) values (%s) returning id", (name,)).fetchone()[0])


def _tx(ext: str, src: str, dst: str, ts: datetime, amount: str = "1000", currency: str = "USD", fmt: str = "ACH") -> dict:
    return {
        "external_id": ext,
        "ts": ts.isoformat(),
        "from_account": src,
        "to_account": dst,
        "amount": amount,
        "currency": currency,
        "payment_format": fmt,
    }


def _ingest(repo: PsycopgRepo, tenant_id: str, rows: list[dict]) -> dict:
    return repo.call(
        "aml_ingest_batch",
        {
            "p_tenant_id": tenant_id,
            "p_idempotency_key": str(uuid.uuid4()),
            "p_payload_sha256": _sha(rows),
            "p_source": "api",
            "p_rows": rows,
        },
    )


def test_run_for_tenant_end_to_end_and_idempotent_reruns(pg_db):
    admin = psycopg.connect(pg_db, autocommit=True)
    repo = PsycopgRepo(pg_db)
    try:
        tenant = _create_tenant(admin, "neoviet_e2e")
        # Anchor transactions 12 hours before now so all ts <= as_of <= now()
        # Noon UTC of the previous day: the day-bucketed typologies (fan-out, pass-through) never straddle midnight,
        # whatever time the suite runs, and every row is still in the past and inside the 72 h window.
        base = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)

        rows = [
            # 2-hop cycle in EUR
            _tx("C2_1", "CA", "CB", base, "1000", "EUR", "Wire"),
            _tx("C2_2", "CB", "CA", base + timedelta(hours=2), "1000", "EUR", "Wire"),
            # 3-hop cycle in VND
            _tx("C3_1", "T1", "T2", base, "2595900", "VND", "ACH"),
            _tx("C3_2", "T2", "T3", base + timedelta(hours=1), "2595900", "VND", "ACH"),
            _tx("C3_3", "T3", "T1", base + timedelta(hours=2), "2595900", "VND", "ACH"),
            # ACH Fan-out (5 distinct recipients)
            *[_tx(f"FO_{i}", "FO_ACC", f"R{i}", base + timedelta(minutes=i), "500", "USD", "ACH") for i in range(5)],
            # ACH Pass-through (3 senders, 2 recipients)
            *[_tx(f"PT_IN_{i}", f"S{i}", "MULE", base + timedelta(minutes=10 + i), "2000", "USD", "ACH") for i in range(3)],
            *[_tx(f"PT_OUT_{i}", "MULE", f"D{i}", base + timedelta(minutes=20 + i), "2900", "USD", "ACH") for i in range(2)],
            # Non-ACH Cheque rows (skipped by ACH rules)
            _tx("CHQ_1", "N1", "N2", base + timedelta(minutes=30), "50", "USD", "Cheque"),
            # Unknown currency row (allowed by DB ISO regex, skipped by detector FX lookup, never 1.0)
            _tx("UNK_1", "UA", "UB", base + timedelta(minutes=31), "999999", "ZZZ", "ACH"),
            _tx("UNK_2", "UB", "UA", base + timedelta(minutes=32), "999999", "ZZZ", "ACH"),
        ]
        _ingest(repo, tenant, rows)

        as_of_1 = admin.execute("select now()").fetchone()[0]
        cfg = DetectionConfig(local_tz="UTC")
        summary1 = run_for_tenant(repo, tenant, as_of=as_of_1, since_hours=72, config=cfg)

        assert summary1["status"] == "ok"
        assert summary1["rows_read"] == len(rows)
        assert summary1["skipped_unknown_currency"] == 2
        assert summary1["skipped_non_ach"] == 3  # 2 Wire + 1 Cheque
        assert summary1["rows_skipped"] == 5
        assert summary1["detections"] == 4
        assert summary1["detections_by_typology"] == {
            "cycles_2hop": 1,
            "cycles_3hop": 1,
            "fan_out": 1,
            "pass_through": 1,
        }
        assert summary1["alerts_created"] == 4
        assert summary1["alerts_existing"] == 0

        # Verify stored alerts in PostgreSQL
        db_alerts = admin.execute(
            "select source, dedupe_key, account, tx_external_ids, severity, reasons, evidence, as_of "
            "from alerts where tenant_id = %s order by dedupe_key",
            (tenant,),
        ).fetchall()
        assert len(db_alerts) == 4
        for source, _key, _acc, tx_ids, _sev, reasons, evidence, alert_as_of in db_alerts:
            assert source == "typology"
            assert len(tx_ids) >= 2
            assert isinstance(reasons, list) and len(reasons) >= 1
            assert "tx_external_ids" in evidence
            assert "tx_amounts_usd" in evidence
            assert "total_amount_usd" in evidence
            assert "thresholds" in evidence
            assert "window" in evidence
            assert alert_as_of == as_of_1

        # Verify run log row in aml_detection_runs
        run_rows = admin.execute(
            "select rows_read, rows_skipped, detections, alerts_created, status "
            "from aml_detection_runs where tenant_id = %s order by id",
            (tenant,),
        ).fetchall()
        assert run_rows == [(len(rows), 5, 4, 4, "ok")]

        # Idempotent re-run at same as_of -> zero duplicate alerts
        summary2 = run_for_tenant(repo, tenant, as_of=as_of_1, since_hours=72, config=cfg)
        assert summary2["alerts_created"] == 0
        assert summary2["alerts_existing"] == 4

        # Overlapping window re-run at a later as_of -> still zero duplicate alerts
        as_of_2 = admin.execute("select now()").fetchone()[0]
        summary3 = run_for_tenant(repo, tenant, as_of=as_of_2, since_hours=72, config=cfg)
        assert summary3["alerts_created"] == 0
        assert summary3["alerts_existing"] == 4
        assert admin.execute("select count(*) from alerts where tenant_id = %s", (tenant,)).fetchone()[0] == 4
        assert admin.execute("select count(*) from aml_detection_runs where tenant_id = %s", (tenant,)).fetchone()[0] == 3
    finally:
        repo.close()
        admin.close()


def test_point_in_time_ignores_transactions_received_after_as_of(pg_db):
    admin = psycopg.connect(pg_db, autocommit=True)
    repo = PsycopgRepo(pg_db)
    try:
        tenant = _create_tenant(admin, "pit_tenant")
        base = (datetime.now(timezone.utc) - timedelta(hours=6)).replace(microsecond=0)
        as_of_early = base + timedelta(hours=3)
        as_of_late = base + timedelta(hours=5)

        # Two transactions that form a 2-hop cycle at base + 0h and base + 1h,
        # but the second leg was only received at base + 4h (after as_of_early!).
        _ingest(
            repo,
            tenant,
            [
                _tx("PIT_1", "PA", "PB", base, "500", "USD", "ACH"),
                _tx("PIT_2", "PB", "PA", base + timedelta(hours=1), "500", "USD", "ACH"),
            ],
        )
        admin.execute(
            "update transactions set received_at = %s where external_id = 'PIT_1'",
            (base + timedelta(hours=2),),
        )
        admin.execute(
            "update transactions set received_at = %s where external_id = 'PIT_2'",
            (base + timedelta(hours=4),),
        )

        # At as_of_early (base + 3h): PIT_2 had not been received yet -> 1 row read, 0 cycles
        early_res = run_for_tenant(repo, tenant, as_of=as_of_early, since_hours=24)
        assert early_res["rows_read"] == 1
        assert early_res["detections"] == 0
        assert early_res["alerts_created"] == 0

        # At as_of_late (base + 5h): PIT_2 has now been received -> 2 rows read, 1 cycle alert anchored at as_of_late
        late_res = run_for_tenant(repo, tenant, as_of=as_of_late, since_hours=24)
        assert late_res["rows_read"] == 2
        assert late_res["detections"] == 1
        assert late_res["alerts_created"] == 1
        stored_as_of = admin.execute("select as_of from alerts where tenant_id = %s", (tenant,)).fetchone()[0]
        assert stored_as_of == as_of_late
    finally:
        repo.close()
        admin.close()


def test_run_all_tenants_and_cli_respect_isolation_and_disabled_tenants(pg_db, monkeypatch, capsys):
    admin = psycopg.connect(pg_db, autocommit=True)
    repo = PsycopgRepo(pg_db)
    try:
        t_a = _create_tenant(admin, "active_a")
        t_b = _create_tenant(admin, "active_b")
        t_disabled = _create_tenant(admin, "disabled_c")

        base = (datetime.now(timezone.utc) - timedelta(hours=4)).replace(microsecond=0)
        # Only tenant A has a cycle; tenant B has 1 lone tx; disabled_c has a cycle before disable
        _ingest(
            repo,
            t_a,
            [
                _tx("A1", "X", "Y", base, "300", "USD", "ACH"),
                _tx("A2", "Y", "X", base + timedelta(hours=1), "300", "USD", "ACH"),
            ],
        )
        _ingest(repo, t_b, [_tx("B1", "X", "Y", base, "300", "USD", "ACH")])
        _ingest(
            repo,
            t_disabled,
            [
                _tx("C1", "X", "Y", base, "300", "USD", "ACH"),
                _tx("C2", "Y", "X", base + timedelta(hours=1), "300", "USD", "ACH"),
            ],
        )
        admin.execute("update tenants set disabled_at = now() where id = %s", (t_disabled,))

        db_now = admin.execute("select now()").fetchone()[0]
        summaries = run_all_tenants(repo, as_of=db_now, since_hours=72)
        assert [s["tenant_id"] for s in summaries] == sorted([t_a, t_b])  # keyset order by tenant id
        by_t = {s["tenant_id"]: s for s in summaries}
        assert by_t[t_a]["alerts_created"] == 1
        assert by_t[t_b]["alerts_created"] == 0
        assert admin.execute("select count(*) from alerts where tenant_id = %s", (t_disabled,)).fetchone()[0] == 0

        # Smoke test CLI `scripts/run_detection.py --since-hours 72` (idempotent second sweep)
        monkeypatch.delenv("AML_SUPABASE_URL", raising=False)
        monkeypatch.delenv("AML_SUPABASE_SERVICE_ROLE_KEY", raising=False)
        monkeypatch.setenv("AML_DATABASE_URL", pg_db)
        exit_code = cli_main(["--since-hours", "72", "--as-of", db_now.isoformat()])
        assert exit_code == 0
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "ok"
        assert out["tenants_processed"] == 2
        assert out["total_alerts_created"] == 0  # already created above
    finally:
        repo.close()
        admin.close()


def test_a_run_without_as_of_uses_the_database_clock(monkeypatch):
    """The job host's clock is never used: a host clock ahead of the database cannot date alerts in the future."""
    from datetime import datetime, timezone

    from aml_detection import runner

    db_time = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    class Repo:
        def __init__(self):
            self.calls = []

        def call(self, fn, args):
            self.calls.append((fn, args))
            if fn == "aml_db_now":
                return db_time
            if fn == "aml_read_tenant_window":
                return []
            return {"created": [], "existing": 0} if fn == "aml_upsert_alerts" else None

    repo = Repo()
    runner.run_for_tenant(repo, "00000000-0000-0000-0000-000000000001")
    window = [a for f, a in repo.calls if f == "aml_read_tenant_window"][0]
    assert window["p_received_by"] == db_time and window["p_until"] == db_time


def test_the_cli_without_as_of_leaves_time_to_the_database():
    """Gemini round 1 HIGH: the scheduled command (no --as-of) used the job host's clock."""
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("run_detection", Path(__file__).resolve().parents[1] / "scripts" / "run_detection.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._parse_as_of(None) is None and mod._parse_as_of("") is None


def test_ids_and_accounts_differing_only_by_tab_or_unicode_space_stay_distinct(pg_db):
    """The schema only btrims plain spaces, so "TX" and "TX\\t" are two stored rows and
    "WA" vs "WA\\u3000" are two accounts. Detection must not merge them (ingest -> detect -> upsert)."""
    admin = psycopg.connect(pg_db, autocommit=True)
    repo = PsycopgRepo(pg_db)
    try:
        tenant = _create_tenant(admin, "whitespace_ids")
        base = (datetime.now(timezone.utc) - timedelta(hours=6)).replace(microsecond=0)
        rows = [
            # Real 2-hop cycle whose two legs have ids differing only by a trailing tab.
            _tx("TX", "WA", "WB", base),
            _tx("TX\t", "WB", "WA", base + timedelta(hours=1)),
            # Not a cycle: the return leg lands on "WC\u3000", a different account from "WC".
            _tx("NB\u00a0", "WC", "WD", base),
            _tx("NB", "WD", "WC\u3000", base + timedelta(hours=1)),
        ]
        _ingest(repo, tenant, rows)
        stored = {
            r[0]
            for r in admin.execute("select external_id from transactions where tenant_id = %s", (tenant,)).fetchall()
        }
        assert stored == {"TX", "TX\t", "NB\u00a0", "NB"}

        as_of = admin.execute("select now()").fetchone()[0]
        summary = run_for_tenant(repo, tenant, as_of=as_of, since_hours=24, config=DetectionConfig(local_tz="UTC"))
        assert summary["status"] == "ok"
        assert summary["rows_read"] == 4
        assert summary["rows_skipped"] == 0
        assert summary["detections_by_typology"].get("cycles_2hop", 0) == 1
        assert summary["alerts_created"] == 1

        tx_ids = admin.execute(
            "select tx_external_ids from alerts where tenant_id = %s", (tenant,)
        ).fetchone()[0]
        assert sorted(tx_ids) == ["TX", "TX\t"]
    finally:
        repo.close()
        admin.close()


def test_an_open_fan_out_alert_escalates_when_more_recipients_appear(pg_db):
    admin = psycopg.connect(pg_db, autocommit=True)
    repo = PsycopgRepo(pg_db)
    try:
        base = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        cfg = DetectionConfig(local_tz="UTC")
        reviewer = str(uuid.uuid4())
        tenants = {status: _create_tenant(admin, f"escalate_{status}") for status in ("open", "in_case", "closed")}

        def recipients(tenant, lo, hi):
            _ingest(repo, tenant, [_tx(f"FO_{i}", "PAYER", f"R{i}", base + timedelta(minutes=i)) for i in range(lo, hi)])
            return run_for_tenant(repo, tenant, since_hours=72, config=cfg)

        def alert(tenant):
            return admin.execute("select id, severity, cardinality(tx_external_ids), reasons, evidence, as_of, status, "
                                 "escalated_at from alerts where tenant_id = %s", (tenant,)).fetchall()

        for status, tenant in tenants.items():
            assert recipients(tenant, 0, 5)["alerts_created"] == 1
            (before,) = alert(tenant)
            assert before[1:3] == ("medium", 5)
            if status != "open":
                admin.execute("insert into tenant_members (tenant_id, user_id, role) values (%s, %s, 'reviewer')", (tenant, reviewer))
                admin.execute("select aml_case_open(%s, %s, %s, 'c')", (tenant, reviewer, [before[0]]))
                if status == "closed":
                    admin.execute("update alerts set status = 'closed' where tenant_id = %s", (tenant,))
                (before,) = alert(tenant)

            # More recipients at the same severity change nothing; reaching 10 raises an open alert once.
            assert recipients(tenant, 5, 7)["alerts_escalated"] == 0
            assert alert(tenant) == [before]
            run = recipients(tenant, 7, 11)
            (after,) = alert(tenant)
            events = admin.execute("select event_type, payload from aml_alert_events where tenant_id = %s", (tenant,)).fetchall()
            if status != "open":
                assert (run["alerts_escalated"], after, events) == (0, before, [])
                continue
            assert (run["alerts_created"], run["alerts_escalated"]) == (0, 1)
            assert after[0] == before[0] and after[1:3] == ("high", 11) and after[4]["out_peers"] == 11
            assert after[5] > before[5] and after[6] == "open" and after[7] is not None
            assert "raised from medium to high" in after[3][-1]
            ((kind, payload),) = events
            assert kind == "severity_raised" and (payload["from"], payload["to"]) == ("medium", "high")
            assert payload["previous"]["evidence"] == before[4] and len(payload["previous"]["tx_external_ids"]) == 5
            assert run_for_tenant(repo, tenant, since_hours=72, config=cfg)["alerts_escalated"] == 0
            with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
                admin.execute("delete from aml_alert_events")
    finally:
        repo.close()
        admin.close()


def test_escalation_never_waits_for_an_alert_being_put_into_a_case(pg_db):
    admin = psycopg.connect(pg_db, autocommit=True)
    repo = PsycopgRepo(pg_db)
    analyst = psycopg.connect(pg_db)
    try:
        tenant = _create_tenant(admin, "escalate_locked")
        now = datetime.now(timezone.utc)
        payload = {"source": "typology", "dedupe_key": "k", "severity": "medium", "account": "A", "as_of": now.isoformat()}
        repo.call("aml_upsert_alerts", {"p_tenant_id": tenant, "p_alerts": [payload]})
        analyst.execute("select 1 from alerts where tenant_id = %s for update", (tenant,))
        repo._conn.execute("set lock_timeout = '2s'")
        res = repo.call("aml_upsert_alerts", {"p_tenant_id": tenant, "p_alerts": [{**payload, "severity": "high"}]})
        assert res["existing"] == 1 and res["escalated"] == []
        analyst.rollback()
        res = repo.call("aml_upsert_alerts", {"p_tenant_id": tenant, "p_alerts": [{**payload, "severity": "high"}]})
        assert len(res["escalated"]) == 1
    finally:
        analyst.close()
        repo.close()
        admin.close()


def test_late_and_backfilled_transactions_are_swept_once(pg_db, monkeypatch):
    from aml_detection import runner

    admin = psycopg.connect(pg_db, autocommit=True)
    repo = PsycopgRepo(pg_db)
    try:
        tenant = _create_tenant(admin, "late_rows")
        cfg = DetectionConfig(local_tz="Asia/Ho_Chi_Minh")
        now = datetime.now(timezone.utc)
        noon = (now - timedelta(days=20)).replace(hour=12, minute=0, second=0, microsecond=0)
        edge = (now - timedelta(hours=60)).replace(microsecond=0)

        def sweep():
            return run_for_tenant(repo, tenant, since_hours=72, config=cfg)

        def age_everything(hours):
            """As if everything so far had happened `hours` earlier (rows 2 h more: past the 1 h overlap)."""
            admin.execute("alter table aml_detection_runs disable trigger user")
            admin.execute("update aml_detection_runs set as_of = as_of - make_interval(hours => %s), "
                          "window_until = window_until - make_interval(hours => %s), window_since = window_since - make_interval(hours => %s)",
                          (hours,) * 3)
            admin.execute("alter table aml_detection_runs enable trigger user")
            admin.execute("update transactions set received_at = greatest(ts, received_at - make_interval(hours => %s))", (hours + 2,))

        # First legs were received in time, 20 days and 80 hours ago; the sweep has long passed them.
        _ingest(repo, tenant, [_tx("OLD_1", "A", "B", noon), _tx("EDGE_1", "C", "D", edge - timedelta(hours=20))])
        assert sweep()["late_days_swept"] == 2
        age_everything(5)
        assert sweep()["late_days_swept"] == 0

        # The legs that close both cycles arrive now. The second is inside 72 h, but its partner is not.
        _ingest(repo, tenant, [_tx("OLD_2", "B", "A", noon + timedelta(hours=20)), _tx("EDGE_2", "D", "C", edge)])
        run = sweep()
        assert (run["alerts_created"], run["late_days_skipped"]) == (2, 0)
        got = {tuple(sorted(r[0])) for r in admin.execute("select tx_external_ids from alerts").fetchall()}
        assert got == {("OLD_1", "OLD_2"), ("EDGE_1", "EDGE_2")}
        age_everything(5)
        assert (sweep()["late_days_swept"], sweep()["alerts_created"]) == (0, 0)

        # A backfill longer than one run sweeps says so.
        monkeypatch.setattr(runner, "MAX_LATE_DAYS", 2)
        _ingest(repo, tenant, [_tx(f"BF_{i}", "X", f"Y{i}", noon - timedelta(days=i)) for i in range(5)])
        run = sweep()
        assert (run["late_days_swept"], run["late_days_skipped"]) == (2, 3)
    finally:
        repo.close()
        admin.close()
