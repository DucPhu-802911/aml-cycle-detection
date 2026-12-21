"""/api/v1/transactions end to end: FastAPI -> PsycopgRepo (service_role) -> the real migrations on PG16."""
from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient  # noqa: E402

from api import scorer  # noqa: E402
from api.aml_service import ingest as ingest_mod  # noqa: E402
from api.aml_service.repo import PsycopgRepo, set_repo  # noqa: E402
from api.main import app  # noqa: E402


def _new_key(repo: PsycopgRepo, tenant: str, prefix: str) -> str:
    key = f"amlk_{prefix}_{secrets.token_urlsafe(24)}"
    repo.call("aml_create_api_key", {"p_tenant_id": tenant, "p_prefix": prefix,
                                     "p_key_sha256": hashlib.sha256(key.encode()).hexdigest(), "p_label": "test"})
    return key


@pytest.fixture()
def svc(pg_db):
    repo = PsycopgRepo(pg_db)
    set_repo(repo)
    admin = psycopg.connect(pg_db, autocommit=True)
    tenant = str(repo.call("aml_create_tenant", {"p_name": "neoviet", "p_base_currency": "VND"}))
    key = _new_key(repo, tenant, "nvtest01")
    with TestClient(app) as client:
        yield client, repo, admin, tenant, key
    set_repo(None)
    repo.close()
    admin.close()


def _tx(ext: str, minutes_ago: int = 60, **over) -> dict:
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).replace(microsecond=0)
    row = {"external_id": ext, "ts": ts.isoformat(), "from_account": "ACC-1", "to_account": "ACC-2",
           "amount": "2500000", "currency": "VND", "payment_format": "Wire",
           "counterparty_name": "Nguyen Van A", "counterparty_country": "VN"}
    row.update(over)
    return {k: v for k, v in row.items() if v is not None}


def _post(client, key, rows, idem=None, **headers):
    h = {"X-API-Key": key, "Idempotency-Key": idem or str(uuid.uuid4()), **headers}
    return client.post("/api/v1/transactions", content=json.dumps({"transactions": rows}),
                       headers={"Content-Type": "application/json", **h})


def _count(admin, table="transactions"):
    return admin.execute(f"select count(*) from {table}").fetchone()[0]


# -- auth ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "nope"}, {"X-API-Key": "amlk_nvtest01_" + "x" * 30},
                                     {"Authorization": "Basic abc"}])
def test_requests_without_a_valid_key_are_401(svc, headers):
    client, *_ = svc
    r = client.post("/api/v1/transactions", content="[]",
                    headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid.uuid4()), **headers})
    assert r.status_code == 401


def test_a_bearer_key_works_and_a_revoked_key_does_not(svc):
    client, repo, admin, tenant, key = svc
    r = client.post("/api/v1/transactions", content=json.dumps([_tx("T1")]),
                    headers={"Authorization": f"Bearer {key}", "Idempotency-Key": str(uuid.uuid4()),
                             "Content-Type": "application/json"})
    assert r.status_code == 201, r.text
    admin.execute("update api_keys set revoked_at = now()")
    assert _post(client, key, [_tx("T2")]).status_code == 401


@pytest.mark.parametrize("idem", [None, "not-a-uuid"])
def test_an_idempotency_key_uuid_is_required(svc, idem):
    client, _, admin, _, key = svc
    h = {"X-API-Key": key, "Content-Type": "application/json"}
    if idem:
        h["Idempotency-Key"] = idem
    r = client.post("/api/v1/transactions", content=json.dumps([_tx("T1")]), headers=h)
    assert r.status_code == 400 and _count(admin) == 0


# -- ingestion -------------------------------------------------------------------------------------
def test_a_batch_is_stored_scored_and_an_identical_replay_returns_the_stored_result(svc):
    client, _, admin, _, key = svc
    rows = [_tx("T1"), _tx("T2", minutes_ago=30, amount="125000.5")]
    idem = str(uuid.uuid4())
    r = _post(client, key, rows, idem)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["inserted"] == 2 and body["scored"] == 2 and body["not_scored"] == [] and not body["replayed"]
    assert "threshold" in body["model"]
    again = _post(client, key, rows, idem)
    assert again.status_code == 200 and again.json()["replayed"] and again.json()["batch_id"] == body["batch_id"]
    assert _count(admin) == 2


def test_the_same_key_with_another_payload_is_409(svc):
    client, _, admin, _, key = svc
    idem = str(uuid.uuid4())
    assert _post(client, key, [_tx("T1")], idem).status_code == 201
    assert _post(client, key, [_tx("T1", amount="9")], idem).status_code == 409


def test_resending_known_rows_reports_duplicates_and_conflicts_without_rescoring(svc):
    client, _, admin, _, key = svc
    first = _tx("T1")
    _post(client, key, [first])
    body = _post(client, key, [first, _tx("T1b"), {**first, "external_id": "T1", "amount": "1"}][0:2]).json()
    assert body["duplicates"] == ["T1"] and body["inserted"] == 1 and body["scored"] == 1
    body = _post(client, key, [{**first, "amount": "1"}]).json()
    assert body["conflicts"] == ["T1"] and body["inserted"] == 0 and body["scored"] == 0


@pytest.mark.parametrize("bad, field", [
    ({"currency": "THB"}, "currency"), ({"currency": "vnd"}, "currency"), ({"amount": "-1"}, "amount"),
    ({"amount": "1.23456"}, "amount"), ({"amount": "NaN"}, "amount"), ({"ts": "2026-12-01T09:00:00"}, "ts"),
    ({"ts": "yesterday"}, "ts"), ({"amount_received": "5"}, "amount_received"),
    ({"counterparty_country": "VNM"}, "counterparty_country"), ({"from_account": "  "}, "from_account"),
    ({"surprise": 1}, "surprise"),
])
def test_invalid_rows_reject_the_batch_with_per_row_errors(svc, bad, field):
    client, _, admin, _, key = svc
    r = _post(client, key, [_tx("OK"), _tx("BAD", **bad)])
    assert r.status_code == 422, r.text
    errors = r.json()["detail"]["errors"]
    assert any(e["row"] == 1 and e["field"] == field for e in errors), errors
    assert _count(admin) == 0 and _count(admin, "ingest_batches") == 0


def test_a_future_timestamp_is_rejected(svc):
    client, _, admin, _, key = svc
    future = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
    r = _post(client, key, [_tx("T1", ts=future)])
    assert r.status_code == 422 and _count(admin) == 0


def test_rows_the_model_cannot_score_are_stored_and_reported(svc):
    client, _, admin, _, key = svc
    body = _post(client, key, [_tx("T1", payment_format="QR"), _tx("T2", payment_format=None)]).json()
    assert body["inserted"] == 2 and body["scored"] == 0
    assert {n["external_id"] for n in body["not_scored"]} == {"T1", "T2"}
    assert all("payment_format" in n["reason"] for n in body["not_scored"])


def test_csv_ingestion_and_unknown_columns(svc):
    client, _, admin, _, key = svc
    ts = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
    csv_body = ("external_id,ts,from_account,to_account,amount,currency,payment_format\n"
                f"C1,{ts},ACC-1,ACC-2,100000,VND,ACH\nC2,{ts},ACC-2,ACC-3,50,USD,Wire\n")
    h = {"X-API-Key": key, "Idempotency-Key": str(uuid.uuid4()), "Content-Type": "text/csv"}
    r = client.post("/api/v1/transactions/csv", content=csv_body, headers=h)
    assert r.status_code == 201 and r.json()["inserted"] == 2, r.text
    h["Idempotency-Key"] = str(uuid.uuid4())
    r = client.post("/api/v1/transactions/csv", content="external_id,oops\nX,1\n", headers=h)
    assert r.status_code == 422


def test_tenants_are_isolated(svc):
    client, repo, admin, _, key = svc
    other = str(repo.call("aml_create_tenant", {"p_name": "other", "p_base_currency": "USD"}))
    other_key = _new_key(repo, other, "othr0001")
    _post(client, key, [_tx("T1")])
    body = _post(client, other_key, [_tx("T1", amount="1")]).json()
    assert body["inserted"] == 1 and body["conflicts"] == []
    assert admin.execute("select count(distinct tenant_id) from transactions").fetchone()[0] == 2


# -- scoring inputs and alerts ---------------------------------------------------------------------
def test_history_is_the_tenants_own_earlier_activity_on_the_same_accounts(svc, monkeypatch):
    client, repo, _, _, key = svc
    other = str(repo.call("aml_create_tenant", {"p_name": "other", "p_base_currency": "VND"}))
    other_key = _new_key(repo, other, "othr0002")
    _post(client, key, [_tx("OLD", minutes_ago=3 * 24 * 60), _tx("ANCIENT", minutes_ago=9 * 24 * 60),
                        _tx("ELSEWHERE", from_account="ZZZ", to_account="YYY")])
    _post(client, other_key, [_tx("FOREIGN", minutes_ago=120)])
    seen = {}

    def fake_score(tx_rows, hist_rows, model):
        seen["tx"] = [r["tx_id"] for r in tx_rows]
        seen["hist"] = sorted(r["tx_id"] for r in hist_rows)
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": False, "risk_probability": 0.1, "risk_band": "Low",
             "risk_score": 10.0, "reasons": []} for r in tx_rows]}

    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    body = _post(client, key, [_tx("NEW", minutes_ago=10)]).json()
    assert seen["tx"] == ["NEW"] and seen["hist"] == ["OLD"] and body["history_rows"] == 1


def test_flagged_rows_become_deduplicated_alerts_and_a_replay_completes_them(svc, monkeypatch):
    client, _, admin, _, key = svc

    def fake_score(tx_rows, hist_rows, model):
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": r["tx_id"] == "HOT", "risk_probability": 0.97 if r["tx_id"] == "HOT" else 0.1,
             "risk_band": "High" if r["tx_id"] == "HOT" else "Low", "risk_score": 97.0,
             "reasons": [{"feature": "fan_out", "contribution": 1.2}]} for r in tx_rows]}

    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    rows = [_tx("HOT"), _tx("COLD")]
    idem = str(uuid.uuid4())
    admin.execute("revoke execute on function aml_upsert_alerts(uuid, jsonb) from service_role")
    assert _post(client, key, rows, idem).status_code == 503  # storage committed, alert step failed
    admin.execute("grant execute on function aml_upsert_alerts(uuid, jsonb) to service_role")
    assert _count(admin) == 2 and _count(admin, "alerts") == 0
    body = _post(client, key, rows, idem).json()
    assert body["replayed"] and body["alerts_created"] == 1
    again = _post(client, key, rows, idem).json()
    assert again["alerts_created"] == 0 and again["alerts_flagged"] == 1
    a = admin.execute("select source, dedupe_key, severity, account, tx_external_ids, as_of <= created_at from alerts").fetchone()
    assert a == ("tx_model", "tx_model:HOT", "high", "ACC-1", ["HOT"], True)


def test_the_real_model_scores_a_batch_end_to_end(svc):
    client, _, _, _, key = svc
    rows = [_tx(f"R{i}", minutes_ago=200 - i, from_account=f"A{i % 3}", to_account=f"B{i % 5}",
                amount=str(100000 + i * 1000), payment_format=["ACH", "Wire", "Cash"][i % 3]) for i in range(30)]
    body = _post(client, key, rows).json()
    assert body["scored"] == 30 and 0 <= body["alerts_flagged"] <= 30
