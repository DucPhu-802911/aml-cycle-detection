"""In-memory runner, repository, and CLI tests (no PostgreSQL required).

Complements tests/test_detection_e2e.py (real PostgreSQL 16) so runner paging, chunked alert
upserts, point-in-time enforcement, idempotency, error logging, and scripts/run_detection.py
are always exercised even when AML_TEST_DATABASE_URL is unset.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from aml_detection import DetectionConfig, RepoError, run_all_tenants, run_for_tenant
from aml_detection.repo import _from_db_message
from scripts.run_detection import main as cli_main


class FakeRepo:
    """Minimal in-memory implementation of the T1/T4 RPC contract."""

    def __init__(self) -> None:
        self.tenants: dict[str, bool] = {}  # id -> active
        self.transactions: list[dict[str, Any]] = []
        self.alerts: dict[tuple[str, str], dict[str, Any]] = {}
        self.runs: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_on_upsert_tenant: str | None = None
        self.fail_on_upsert_call: int | None = None  # 1-based: this aml_upsert_alerts call fails
        self.upsert_calls = 0

    def add_tenant(self, tenant_id: str | None = None, *, active: bool = True) -> str:
        tid = tenant_id or str(uuid.uuid4())
        self.tenants[tid] = active
        return tid

    def add_tx(
        self,
        tenant_id: str,
        external_id: str,
        src: str,
        dst: str,
        ts: datetime,
        *,
        received_at: datetime | None = None,
        amount: str = "1000",
        currency: str = "USD",
        payment_format: str | None = "ACH",
    ) -> None:
        self.transactions.append(
            {
                "id": str(uuid.uuid4()),
                "tenant_id": tenant_id,
                "external_id": external_id,
                "ts": ts,
                "from_account": src,
                "to_account": dst,
                "amount": amount,
                "currency": currency,
                "amount_received": None,
                "currency_received": None,
                "payment_format": payment_format,
                "received_at": received_at or ts,
            }
        )

    def call(self, fn: str, args: dict[str, Any]) -> Any:
        self.calls.append((fn, args))
        if fn == "aml_list_active_tenants":
            return [{"id": tid} for tid, active in self.tenants.items() if active]
        if fn == "aml_read_tenant_window":
            tid = args["p_tenant_id"]
            if not self.tenants.get(tid, False):
                return []
            since = args["p_since"]
            until = args["p_until"]
            received_by = args["p_received_by"]
            before_ts = args["p_before_ts"]
            before_id = args["p_before_id"]
            limit = min(max(int(args.get("p_limit") or 1000), 1), 1000)

            rows = [
                r
                for r in self.transactions
                if r["tenant_id"] == tid
                and since <= r["ts"] <= until
                and r["received_at"] <= received_by
            ]
            rows.sort(key=lambda r: (r["ts"], r["id"]), reverse=True)
            if before_ts is not None:
                rows = [r for r in rows if (r["ts"], r["id"]) < (before_ts, before_id)]
            return rows[:limit]
        if fn == "aml_late_transaction_days":
            return []  # covered on PostgreSQL in tests/test_detection_e2e.py
        if fn == "aml_upsert_alerts":
            tid = args["p_tenant_id"]
            self.upsert_calls += 1
            if tid == self.fail_on_upsert_tenant or self.upsert_calls == self.fail_on_upsert_call:
                raise RepoError(503, "simulated upsert failure")
            created: list[str] = []
            existing = 0
            for alert in args["p_alerts"]:
                key = (tid, alert["dedupe_key"])
                if key in self.alerts:
                    existing += 1
                else:
                    aid = str(uuid.uuid4())
                    self.alerts[key] = {"id": aid, **alert}
                    created.append(aid)
            return {"created": created, "existing": existing}
        if fn == "aml_record_detection_run":
            run_id = len(self.runs) + 1
            self.runs.append({"id": run_id, **args})
            return run_id
        raise AssertionError(f"Unexpected RPC: {fn}")


def test_runner_pages_window_enforces_pit_and_is_idempotent():
    repo = FakeRepo()
    t = repo.add_tenant()
    base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    as_of = base + timedelta(hours=10)

    # 1,050 background rows to force 2 keyset pages (> 1000) + a 2-hop cycle + a late-arriving cycle
    for i in range(1050):
        repo.add_tx(t, f"BG_{i}", f"SRC_{i}", f"DST_{i}", base + timedelta(seconds=i), payment_format="Wire")
    repo.add_tx(t, "C1", "A", "B", base + timedelta(hours=1))
    repo.add_tx(t, "C2", "B", "A", base + timedelta(hours=2))
    # Late arrival: ts <= as_of, but received_at > as_of -> MUST be ignored at as_of
    repo.add_tx(t, "L1", "LA", "LB", base + timedelta(hours=1), received_at=as_of - timedelta(minutes=1))
    repo.add_tx(t, "L2", "LB", "LA", base + timedelta(hours=2), received_at=as_of + timedelta(minutes=5))

    s1 = run_for_tenant(repo, t, as_of=as_of, since_hours=72, config=DetectionConfig(local_tz="UTC"))
    assert s1["rows_read"] == 1053
    assert s1["skipped_non_ach"] == 1050
    assert s1["detections"] == 1
    assert s1["alerts_created"] == 1
    read_calls = [c for c in repo.calls if c[0] == "aml_read_tenant_window"]
    assert len(read_calls) == 2

    # Idempotent re-run at shifted overlapping window
    s2 = run_for_tenant(
        repo, t, as_of=as_of + timedelta(minutes=1), since_hours=72, config=DetectionConfig(local_tz="UTC")
    )
    assert s2["alerts_created"] == 0
    assert s2["alerts_existing"] == 1

    # Once as_of advances past L2's received_at, the second cycle is detected
    s3 = run_for_tenant(
        repo, t, as_of=as_of + timedelta(minutes=10), since_hours=72, config=DetectionConfig(local_tz="UTC")
    )
    assert s3["detections"] == 2
    assert s3["alerts_created"] == 1
    assert s3["alerts_existing"] == 1
    assert len(repo.runs) == 3


def test_run_all_tenants_records_error_without_stopping_other_tenants():
    repo = FakeRepo()
    t_bad = repo.add_tenant()
    t_good = repo.add_tenant()
    t_off = repo.add_tenant(active=False)
    repo.fail_on_upsert_tenant = t_bad

    base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    for tid in (t_bad, t_good, t_off):
        repo.add_tx(tid, f"X1_{tid}", "A", "B", base)
        repo.add_tx(tid, f"X2_{tid}", "B", "A", base + timedelta(hours=1))

    summaries = run_all_tenants(repo, as_of=base + timedelta(hours=2), since_hours=24)
    assert [s["tenant_id"] for s in summaries] == [t_bad, t_good]
    assert summaries[0]["status"] == "error"
    assert summaries[1]["status"] == "ok"
    assert summaries[1]["alerts_created"] == 1
    assert [r["p_status"] for r in repo.runs] == ["error", "ok"]


def test_a_failing_second_alert_chunk_logs_the_alerts_already_created(monkeypatch):
    from aml_detection import runner

    monkeypatch.setattr(runner, "ALERT_UPSERT_CHUNK", 2)
    repo = FakeRepo()
    t = repo.add_tenant()
    base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    for i in range(3):  # three separate 2-hop cycles: chunks of 2 and 1
        repo.add_tx(t, f"P{i}", f"A{i}", f"B{i}", base + timedelta(minutes=i))
        repo.add_tx(t, f"Q{i}", f"B{i}", f"A{i}", base + timedelta(hours=1, minutes=i))
    repo.fail_on_upsert_call = 2
    as_of = base + timedelta(hours=2)
    with pytest.raises(RepoError):
        run_for_tenant(repo, t, as_of=as_of, since_hours=24)
    (run,) = repo.runs
    assert (run["p_status"], run["p_detections"], run["p_alerts_created"]) == ("error", 3, 2) and len(repo.alerts) == 2
    # The next sweep adds only what is missing.
    again = run_for_tenant(repo, t, as_of=as_of, since_hours=24)
    assert (again["alerts_created"], again["alerts_existing"]) == (1, 2)


def test_repo_error_tag_mapping_and_cli_smoke(monkeypatch, capsys):
    err = _from_db_message("ERROR: [AML_VALIDATION] detection window is at most 31 days")
    assert err.status == 422 and err.tag == "AML_VALIDATION"
    err_forb = _from_db_message("[AML_FORBIDDEN] Unknown or disabled tenant")
    assert err_forb.status == 403 and err_forb.tag == "AML_FORBIDDEN"
    err_other = _from_db_message("unexpected internal failure")
    assert err_other.status == 503 and err_other.tag is None

    repo = FakeRepo()
    t = repo.add_tenant()
    base = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)
    repo.add_tx(t, "T1", "A", "B", base)
    repo.add_tx(t, "T2", "B", "A", base + timedelta(hours=1))

    monkeypatch.setattr("scripts.run_detection.get_repo", lambda: repo)
    rc = cli_main(["--since-hours", "72", "--as-of", "2026-12-01T05:00:00Z"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["tenants_processed"] == 1
    assert payload["total_detections"] == 1
    assert payload["total_alerts_created"] == 1


def test_tenants_are_listed_across_pages():
    """dot round 2 HIGH: with PostgREST's 1000-row cap, tenant 1001 must still be swept."""
    from aml_detection.runner import list_active_tenants

    ids = sorted(f"{i:08d}-0000-4000-8000-000000000000" for i in range(1001))

    class Paged:
        def call(self, fn, args):
            assert fn == "aml_list_active_tenants"
            after, limit = args["p_after"], args["p_limit"]
            return [{"id": t} for t in ids if after is None or t > after][:limit]

    assert list_active_tenants(Paged()) == ids


def test_cycle_keys_are_unambiguous_when_ids_contain_commas():
    from aml_detection.alerts import cycle_dedupe_key

    assert cycle_dedupe_key(["a,b", "c"]) != cycle_dedupe_key(["a", "b,c"])
    assert cycle_dedupe_key(["c", "a,b"]) == cycle_dedupe_key(["a,b", "c"])
    assert cycle_dedupe_key(["x", "y"]) == "typology:cycle:x,y"


def test_the_cli_runs_and_reports_as_of_when_it_is_omitted(monkeypatch, capsys):
    import importlib.util
    import json
    from datetime import datetime, timezone
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("run_detection_cli", Path(__file__).resolve().parents[1] / "scripts" / "run_detection.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    db_time = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    for tenants in ([{"id": "00000000-0000-4000-8000-000000000001"}], []):
        calls: list[str] = []

        class Repo:
            def call(self, fn, args, _tenants=tenants, _calls=calls):
                _calls.append(fn)
                if fn == "aml_db_now":
                    return db_time
                if fn == "aml_list_active_tenants":
                    return _tenants if args["p_after"] is None else []
                if fn == "aml_read_tenant_window":
                    return []
                return {"created": [], "existing": 0} if fn == "aml_upsert_alerts" else None

        monkeypatch.setattr(mod, "get_repo", lambda: Repo())
        rc = mod.main(["--since-hours", "72"])
        payload = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert payload["as_of"] == db_time.isoformat()  # top-level, also with 0 tenants
        assert payload["tenants_processed"] == len(tenants)
        assert calls.count("aml_db_now") == 1  # one database-clock read per sweep
