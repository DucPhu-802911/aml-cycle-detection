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

    monkeypatch.setattr(screening, "screener", broken)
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
