"""T3b: sanctions screening inside /api/v1/transactions, against the committed OFAC + UN snapshot."""
from __future__ import annotations

import json
import secrets
import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient  # noqa: E402

from api.aml_service import screening  # noqa: E402
from api.aml_service.repo import PsycopgRepo, set_repo  # noqa: E402
from api.main import app  # noqa: E402


@pytest.fixture(scope="module")
def listed_name() -> str:
    """A real OFAC individual from the committed snapshot that the screener matches to itself."""
    s = screening.screener()
    for e in s.entries if hasattr(s, "entries") else []:
        if e["list"] == "OFAC_SDN" and e["entity_type"] == "individual" and len(e["primary_name"]) > 12:
            if any(h.entry_id == e["entry_id"] for h in s.screen(e["primary_name"])):
                return e["primary_name"]
    from aml_sanctions.match import load_entries_parquet
    for e in load_entries_parquet():
        if e["list"] == "OFAC_SDN" and e["entity_type"] == "individual" and len(e["primary_name"]) > 12:
            if any(h.entry_id == e["entry_id"] for h in s.screen(e["primary_name"])):
                return e["primary_name"]
    raise AssertionError("no self-matching OFAC individual in the snapshot")


@pytest.fixture()
def svc(pg_db):
    repo = PsycopgRepo(pg_db)
    set_repo(repo)
    admin = psycopg.connect(pg_db, autocommit=True)
    tenant = str(repo.call("aml_create_tenant", {"p_name": "neoviet", "p_base_currency": "VND"}))
    key = f"amlk_scr00001_{secrets.token_urlsafe(24)}"
    repo.call("aml_create_api_key", {"p_tenant_id": tenant, "p_prefix": "scr00001",
                                     "p_key_sha256": hashlib.sha256(key.encode()).hexdigest(), "p_label": "t"})
    with TestClient(app) as client:
        yield client, admin, key
    set_repo(None)
    repo.close()
    admin.close()


def _tx(ext, name, **over):
    ts = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
    row = {"external_id": ext, "ts": ts, "from_account": "ACC-1", "to_account": "ACC-2", "amount": "5000000",
           "currency": "VND", "payment_format": "Wire", "counterparty_name": name, "counterparty_country": "VN"}
    row.update(over)
    return row


def _post(client, key, rows, idem=None):
    return client.post("/api/v1/transactions", content=json.dumps({"transactions": rows}),
                       headers={"X-API-Key": key, "Idempotency-Key": idem or str(uuid.uuid4()), "Content-Type": "application/json"})


def test_a_listed_counterparty_raises_a_sanctions_alert_with_evidence(svc, listed_name):
    client, admin, key = svc
    r = _post(client, key, [_tx("S1", listed_name), _tx("S2", "Cong ty TNHH Banh Mi Ngon")])
    assert r.status_code == 201, r.text
    body = r.json()["sanctions"]
    assert body["names_screened"] == 2 and body["hits"] >= 1 and body["alerts_created"] >= 1
    a = admin.execute("select source, severity, tx_external_ids, evidence->>'list', evidence->>'screened_name' "
                      "from alerts where source = 'sanctions'").fetchall()
    assert all(x[0] == "sanctions" and x[1] == "high" and x[2] == ["S1"] and x[4] == listed_name for x in a)


def test_every_batch_records_the_list_versions_even_without_hits(svc):
    client, admin, key = svc
    body = _post(client, key, [_tx("C1", "Cong ty TNHH Banh Mi Ngon")]).json()
    assert body["sanctions"]["hits"] == 0 and set(body["sanctions"]["list_versions"]) == {"OFAC_SDN", "UN"}
    rows = admin.execute("select v.list, s.names_screened, s.hits from batch_screenings s "
                         "join sanctions_list_versions v on v.id = s.list_version_id order by v.list").fetchall()
    assert rows == [("OFAC_SDN", 1, 0), ("UN", 1, 0)]


def test_a_failed_screening_is_completed_by_the_replay_without_duplicates(svc, listed_name, monkeypatch):
    client, admin, key = svc
    rows, idem = [_tx("R1", listed_name)], str(uuid.uuid4())

    def broken():
        raise RuntimeError("snapshot unavailable")

    monkeypatch.setattr(screening, "snapshot", broken)
    r = _post(client, key, rows, idem)
    assert r.status_code == 503 and "replay" in r.text
    monkeypatch.undo()
    assert admin.execute("select count(*) from transactions").fetchone()[0] == 1
    assert admin.execute("select count(*) from batch_screenings").fetchone()[0] == 0
    first = _post(client, key, rows, idem).json()
    again = _post(client, key, rows, idem).json()
    assert first["replayed"] and first["sanctions"]["alerts_created"] >= 1
    assert again["sanctions"]["alerts_created"] == 0 and again["sanctions"]["hits"] == first["sanctions"]["hits"]
    assert admin.execute("select count(*) from batch_screenings").fetchone()[0] == 2


def test_recorded_versions_come_from_the_snapshot_actually_screened(svc, monkeypatch, tmp_path):
    """A lagging manifest.json (interrupted refresh) never mislabels which list versions screened a batch."""
    import json as _json
    from aml_sanctions.config import DEFAULT_PARQUET_PATH
    from aml_sanctions.match import snapshot_manifest

    lagging = tmp_path / "manifest.json"
    lagging.write_text(_json.dumps({"versions": {"OFAC_SDN": "1999-01-01", "UN": "1999-01-01"}}), encoding="utf-8")
    monkeypatch.setattr(screening, "MANIFEST_PATH", lagging)
    client, admin, key = svc
    body = _post(client, key, [_tx("V1", "Cong ty TNHH Banh Mi Ngon")]).json()
    assert body["sanctions"]["list_versions"] == snapshot_manifest(DEFAULT_PARQUET_PATH)["versions"]


# -- review round 1 --------------------------------------------------------------------------------
def test_more_than_5000_alerts_commit_in_one_transaction_and_a_screened_batch_is_kept(svc, pg_db):
    client, admin, key = svc
    body = _post(client, key, [_tx("M1", "Cong ty TNHH Banh Mi Ngon")]).json()
    batch = body["batch_id"]
    tenant = str(admin.execute("select tenant_id from ingest_batches where id = %s", (batch,)).fetchone()[0])
    admin.execute("delete from batch_screenings")
    as_of = admin.execute("select created_at from ingest_batches where id = %s", (batch,)).fetchone()[0].isoformat()
    alerts = [{"source": "sanctions", "dedupe_key": f"bulk:{i}", "severity": "high", "as_of": as_of} for i in range(5001)]
    with psycopg.connect(pg_db, autocommit=True) as conn:
        conn.execute("set role service_role")
        versions = json.dumps(screening.list_versions(1, {}))
        res = conn.execute("select aml_screen_commit(%s, %s, %s::jsonb, %s::jsonb)",
                           (tenant, batch, versions, json.dumps(alerts))).fetchone()[0]
        assert len(res["created"]) == 5001 and res["versions_recorded"] == 2
        again = conn.execute("select aml_screen_commit(%s, %s, %s::jsonb, %s::jsonb)",
                             (tenant, batch, versions, json.dumps([{**alerts[0], "dedupe_key": "late"}]))).fetchone()[0]
        assert again["already_screened"] and again["created"] == []
    assert admin.execute("select count(*) from alerts where dedupe_key = 'late'").fetchone()[0] == 0


def test_a_model_failure_does_not_skip_screening(svc, listed_name, monkeypatch):
    from api import scorer
    client, admin, key = svc

    def no_model(*a, **k):
        raise RuntimeError("model file missing")

    monkeypatch.setattr(scorer, "get_model", no_model)
    r = _post(client, key, [_tx("MF1", listed_name)])
    assert r.status_code == 503 and r.json()["detail"]["unfinished"] == ["model_scoring"]
    assert admin.execute("select count(*) from batch_screenings").fetchone()[0] == 2
    assert admin.execute("select count(*) from alerts where source = 'sanctions'").fetchone()[0] >= 1


def test_the_matcher_and_its_versions_reload_together_when_the_snapshot_changes(monkeypatch, tmp_path):
    import os
    import shutil
    from aml_sanctions.config import DEFAULT_PARQUET_PATH

    copy = tmp_path / "entries.parquet"
    shutil.copy(DEFAULT_PARQUET_PATH, copy)
    monkeypatch.setattr(screening, "_snapshot_path", lambda: copy)
    screening.reset_screener()
    s1, m1 = screening.snapshot()
    assert screening.snapshot()[0] is s1  # cached while the file is unchanged
    st = copy.stat()
    os.utime(copy, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    s2, m2 = screening.snapshot()
    assert s2 is not s1 and m2["snapshot_id"] == m1["snapshot_id"]
    screening.reset_screener()


# -- review round 1 (Gemini) -----------------------------------------------------------------------
def test_a_replay_reports_the_recorded_screening_and_never_rescreens(svc, listed_name, monkeypatch):
    client, admin, key = svc
    rows, idem = [_tx("RR1", listed_name)], str(uuid.uuid4())
    first = _post(client, key, rows, idem).json()["sanctions"]
    calls = []
    real = screening.snapshot

    def counting():
        calls.append(1)
        return real()

    monkeypatch.setattr(screening, "snapshot", counting)
    again = _post(client, key, rows, idem).json()["sanctions"]
    assert calls == [] and again["already_screened"] and again["list_versions"] == first["list_versions"]
    assert again["hits"] == first["hits"]


def test_repeated_counterparties_are_screened_once(svc, monkeypatch):
    client, admin, key = svc
    s, _ = screening.snapshot()
    seen = []
    real_screen = type(s).screen

    def counting(self, name, *a, **k):
        seen.append(name)
        return real_screen(self, name, *a, **k)

    monkeypatch.setattr(type(s), "screen", counting)
    rows = [_tx(f"P{i}", "Cong ty TNHH Banh Mi Ngon") for i in range(50)]
    assert _post(client, key, rows).status_code == 201
    assert seen == ["Cong ty TNHH Banh Mi Ngon"]


def test_the_container_image_ships_the_sanctions_library_and_snapshot():
    from pathlib import Path
    docker = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text(encoding="utf-8")
    for needed in ("aml_sanctions", "config/sanctions.yml", "data/sanctions/entries.parquet"):
        assert needed in docker, needed
