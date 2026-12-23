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

    def fake_score(tx_rows, hist_rows, model, **_):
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

    def fake_score(tx_rows, hist_rows, model, **_):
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
    # as_of comes from the database clock: exactly when the batch was stored.
    assert admin.execute("select a.as_of = b.created_at from alerts a join ingest_batches b on b.id = %s",
                         (body["batch_id"],)).fetchone()[0]


def test_the_real_model_scores_a_batch_end_to_end(svc):
    client, _, _, _, key = svc
    rows = [_tx(f"R{i}", minutes_ago=200 - i, from_account=f"A{i % 3}", to_account=f"B{i % 5}",
                amount=str(100000 + i * 1000), payment_format=["ACH", "Wire", "Cash"][i % 3]) for i in range(30)]
    body = _post(client, key, rows).json()
    assert body["scored"] == 30 and 0 <= body["alerts_flagged"] <= 30


# -- review round 1 --------------------------------------------------------------------------------
def test_no_reason_is_built_on_the_placeholder_banks(svc, monkeypatch):
    from pipeline.tx_scoring import LightGBMNumpyModel

    client, _, _, _, key = svc
    given, explain = [], LightGBMNumpyModel.explain_row

    def bank_heavy(self, x_row, contrib_row, **kw):
        contrib = contrib_row.copy()
        contrib[self.feature_names.index("is_same_bank")] = 100.0  # by far the strongest driver
        given.append(explain(self, x_row, contrib, **kw))
        return given[-1]

    monkeypatch.setattr(LightGBMNumpyModel, "explain_row", bank_heavy)
    assert _post(client, key, [_tx("T1")]).status_code == 201
    assert given and all(r["code"] != "BANK_CORRIDOR" for reasons in given for r in reasons)


def test_a_replay_uses_the_history_known_when_the_batch_was_stored(svc, monkeypatch):
    client, _, _, _, key = svc
    _post(client, key, [_tx("EARLY", minutes_ago=600)])
    seen = []

    def fake_score(tx_rows, hist_rows, model, **_):
        seen.append(sorted(r["tx_id"] for r in hist_rows))
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": False, "risk_probability": 0.1, "risk_band": "Low",
             "risk_score": 10.0, "reasons": []} for r in tx_rows]}

    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    rows, idem = [_tx("NEW", minutes_ago=10)], str(uuid.uuid4())
    _post(client, key, rows, idem)
    _post(client, key, [_tx("LATE_ARRIVAL", minutes_ago=300)])  # older ts, received after NEW's batch
    _post(client, key, rows, idem)  # replay
    assert seen[1] == ["EARLY"] and seen[-1] == ["EARLY"]


def test_a_batch_spanning_more_than_31_days_is_scored_in_windows(svc):
    client, _, _, _, key = svc
    rows = [_tx(f"S{d}", minutes_ago=d * 24 * 60) for d in (1, 20, 45, 80)]
    r = _post(client, key, rows)
    assert r.status_code == 201, r.text
    assert r.json()["scored"] == 4


def test_amounts_beyond_the_model_range_are_stored_but_not_scored_and_never_break_history(svc):
    client, _, _, _, key = svc
    body = _post(client, key, [_tx("HUGE", amount="5000000000000000")]).json()
    assert body["inserted"] == 1 and body["scored"] == 0 and "1e15" in body["not_scored"][0]["reason"]
    later = _post(client, key, [_tx("NEXT", minutes_ago=5)])
    assert later.status_code == 201 and later.json()["scored"] == 1


@pytest.mark.parametrize("raw_amount, status", [("1e25", 422), ("1" + "0" * 30, 422), ("Infinity", 422)])
def test_out_of_range_amount_strings_are_422_not_500(svc, raw_amount, status):
    client, _, admin, _, key = svc
    assert _post(client, key, [_tx("T1", amount=raw_amount)]).status_code == status
    assert _count(admin) == 0


def test_json_numbers_are_read_exactly(svc):
    client, _, admin, _, key = svc
    raw = '{"transactions": [' + json.dumps(_tx("N1"))[:-1] + ', "amount": 100.1}]}'
    raw = raw.replace('"amount": "2500000", ', "")
    r = client.post("/api/v1/transactions", content=raw,
                    headers={"X-API-Key": key, "Idempotency-Key": str(uuid.uuid4()), "Content-Type": "application/json"})
    assert r.status_code == 201, r.text
    assert str(admin.execute("select amount from transactions").fetchone()[0]) == "100.1000"
    bad = raw.replace("100.1", "1.234567").replace('"N1"', '"N2"')
    r = client.post("/api/v1/transactions", content=bad,
                    headers={"X-API-Key": key, "Idempotency-Key": str(uuid.uuid4()), "Content-Type": "application/json"})
    assert r.status_code == 422


@pytest.mark.parametrize("field, value", [("external_id", {"x": 1}), ("from_account", 12345),
                                          ("counterparty_name", ["Nguyen"]), ("amount", True), ("ts", 1766300000)])
def test_wrong_json_types_are_rejected(svc, field, value):
    client, _, admin, _, key = svc
    r = _post(client, key, [_tx("T1", **{field: value})])
    assert r.status_code == 422 and _count(admin) == 0


@pytest.mark.parametrize("csv_body", [
    "external_id,external_id,ts\nA,B,C\n",
    "external_id,,ts\nA,B,C\n",
    "external_id,ts,from_account,to_account,amount,currency\nC1,2026-12-01T09:00:00+07:00,A,B,1,VND,EXTRA\n",
    "external_id,ts,from_account,to_account,amount,currency\nC1,2026-12-01T09:00:00+07:00,A\n",
    'external_id,ts\n"unterminated,2026\n',
])
def test_malformed_csv_is_rejected_without_storing(svc, csv_body):
    client, _, admin, _, key = svc
    h = {"X-API-Key": key, "Idempotency-Key": str(uuid.uuid4()), "Content-Type": "text/csv"}
    r = client.post("/api/v1/transactions/csv", content=csv_body, headers=h)
    assert r.status_code == 422, r.text
    assert _count(admin) == 0


def test_fractions_of_a_second_are_rejected(svc):
    client, _, admin, _, key = svc
    base = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0)
    r = _post(client, key, [_tx("F1", ts=(base + timedelta(microseconds=100)).isoformat())])
    assert r.status_code == 422 and "whole seconds" in r.text and _count(admin) == 0


def test_an_unknown_zone_is_refused_before_anything_is_stored(svc, monkeypatch):
    client, _, admin, _, key = svc
    monkeypatch.setenv("AML_LOCAL_TZ", "Mars/Olympus_Mons")
    r = _post(client, key, [_tx("T1")])
    assert r.status_code == 503 and "not a known time zone" in r.text
    assert _count(admin) == 0


def test_history_is_read_newest_first_across_pages(svc, monkeypatch):
    client, _, _, _, key = svc
    old = [_tx(f"H{i:04d}", minutes_ago=3000 - i, to_account=f"P{i % 7}") for i in range(2400)]
    assert _post(client, key, old).status_code == 201
    seen = {}

    def fake_score(tx_rows, hist_rows, model, **_):
        seen["n"] = len(hist_rows)
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": False, "risk_probability": 0.1, "risk_band": "Low",
             "risk_score": 10.0, "reasons": []} for r in tx_rows]}

    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    body = _post(client, key, [_tx("NOW", minutes_ago=1)]).json()
    assert seen["n"] == 2400 and body["history_rows"] == 2400 and not body["history_truncated"]


def test_the_rate_limit_applies_per_key(svc, monkeypatch):
    from api.aml_service import routes
    client, _, _, _, key = svc
    monkeypatch.setattr(routes, "_limiter", scorer.SlidingWindowRateLimiter(max_requests=1, window_seconds=60))
    assert _post(client, key, [_tx("T1")]).status_code == 201
    assert _post(client, key, [_tx("T2")]).status_code == 429


def test_postgrest_repo_maps_database_errors_to_http_statuses():
    import httpx
    from api.aml_service.repo import PostgrestRepo, RepoError

    def handler(request: httpx.Request) -> httpx.Response:
        fn = request.url.path.rsplit("/", 1)[-1]
        if fn == "aml_conflict":
            return httpx.Response(400, json={"message": "[AML_CONFLICT] Idempotency-Key was already used"})
        if fn == "aml_untagged":
            return httpx.Response(500, json={"message": "connection reset"})
        if fn == "aml_boom":
            raise httpx.ConnectError("down", request=request)
        assert request.headers["apikey"] == "svc" and json.loads(request.content) == {"p_x": "2026-12-01T00:00:00+00:00"}
        return httpx.Response(200, json=[{"ok": 1}])

    repo = PostgrestRepo("https://example.invalid", "svc")
    repo._client = httpx.Client(transport=httpx.MockTransport(handler), headers=repo._client.headers)
    assert repo.call("aml_ok", {"p_x": datetime(2026, 12, 1, tzinfo=timezone.utc)}) == [{"ok": 1}]
    for fn, status in (("aml_conflict", 409), ("aml_untagged", 503), ("aml_boom", 503)):
        with pytest.raises(RepoError) as exc:
            repo.call(fn, {})
        assert exc.value.status == status


# -- review round 2 --------------------------------------------------------------------------------
def test_history_follows_the_order_batches_were_stored_not_their_transaction_start(svc, pg_db):
    client, repo, admin, tenant, key = svc
    late_starter = psycopg.connect(pg_db)
    late_starter.execute("set role service_role")
    late_starter.execute("select now()")  # its transaction starts (and fixes now()) before batch B
    b = _post(client, key, [_tx("B1", minutes_ago=30)]).json()
    rows = [_tx("A1", minutes_ago=40)]
    late_starter.execute("select aml_ingest_batch(%s, %s, %s, 'api', %s::jsonb)",
                         (tenant, str(uuid.uuid4()), ingest_mod.payload_sha256(rows), json.dumps(rows)))
    late_starter.commit()
    late_starter.close()
    hist = repo.call("aml_read_account_history", {
        "p_tenant_id": tenant, "p_batch_id": b["batch_id"], "p_accounts": ["ACC-1", "ACC-2"],
        "p_since": datetime.now(timezone.utc) - timedelta(days=2), "p_until": datetime.now(timezone.utc),
        "p_before_ts": None, "p_before_id": None, "p_limit": 1000})
    assert [h["external_id"] for h in hist] == ["B1"]  # A1 was stored after B, though its SQL transaction began first
    seqs = admin.execute("select seq from ingest_batches order by seq").fetchall()
    assert [s[0] for s in seqs] == [1, 2]


def test_the_history_cap_keeps_the_newest_rows_across_windows(svc, monkeypatch):
    client, repo, _, _, key = svc
    # Two separate 7-day windows with 12 rows each: either one alone is more than the cap, and the newest
    # 10 rows need three pages of 4.
    recent = [_tx(f"R{i:02d}", minutes_ago=10 + i) for i in range(12)]
    old = [_tx(f"O{i:02d}", minutes_ago=45 * 24 * 60 + 10 + i) for i in range(12)]
    assert _post(client, key, old + recent).status_code == 201
    monkeypatch.setattr(ingest_mod, "HISTORY_PAGE", 4)
    monkeypatch.setattr(ingest_mod, "HISTORY_FETCH_CAP", 10)
    seen = {}
    pages = []
    real_call = repo.call

    def counting(fn, args):
        if fn == "aml_read_account_history":
            pages.append(args["p_until"])
        return real_call(fn, args)

    monkeypatch.setattr(repo, "call", counting)

    def fake_score(tx_rows, hist_rows, model, **_):
        seen["hist"] = sorted(r["tx_id"] for r in hist_rows)
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": False, "risk_probability": 0.1, "risk_band": "Low",
             "risk_score": 10.0, "reasons": []} for r in tx_rows]}

    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    targets = [_tx("T_OLD", minutes_ago=45 * 24 * 60), _tx("T_NEW", minutes_ago=1)]
    body = _post(client, key, targets).json()
    assert seen["hist"] == [f"R{i:02d}" for i in range(10)]
    assert body["history_truncated"] and body["history_rows"] == 10
    assert len(pages) == 3 and len(set(pages)) == 1  # the older window is never read once the cap is reached


def test_unrelated_accounts_in_the_batch_do_not_change_a_rows_features(svc, monkeypatch):
    client, _, _, _, key = svc
    vectors, scores = [], []
    real_features, real_score = scorer.compute_features_from_rows, scorer.score_transactions

    def features(tuples, *args, **kwargs):
        ids, X = real_features(tuples, *args, **kwargs)
        by_id = dict(zip((int(i) for i in ids), X))
        vectors.append({t[3]: by_id[int(t[0])].tolist() for t in tuples})  # sender account -> its row's features
        return ids, X

    def score(*args, **kwargs):
        out = real_score(*args, **kwargs)
        scores.append({r["tx_id"]: (r["risk_probability"], r["reasons"]) for r in out["results"]})
        return out

    monkeypatch.setattr(scorer, "compute_features_from_rows", features)
    monkeypatch.setattr(scorer, "score_transactions", score)
    x = _tx("X1", minutes_ago=20, from_account="XA", to_account="XB", payment_format="ACH")
    alone = _post(client, key, [x]).json()
    key2_tenant = svc[1].call("aml_create_tenant", {"p_name": "twin", "p_base_currency": "VND"})
    key2 = _new_key(svc[1], str(key2_tenant), "twin0001")
    # In the same batch, before and after x, all in x's 24-hour bank-pair window.
    noise = [_tx(f"N{i}", minutes_ago=1 + i, from_account=f"U{i}", to_account=f"V{i}", payment_format="ACH") for i in range(40)]
    with_noise = _post(client, key2, [dict(x), *noise]).json()
    assert alone["scored"] == 1 and with_noise["scored"] == 41
    assert len(vectors) == 2
    (sender,) = vectors[0]
    assert sender.endswith("XA") and vectors[1][sender] == vectors[0][sender]
    assert scores[1]["X1"] == scores[0]["X1"]
    from api.aml_service.ingest import _scorer_row
    assert _scorer_row(x, history=False)["from_bank"] != _scorer_row(noise[0], history=False)["from_bank"]


def test_postgrest_amounts_are_exact_decimals():
    import httpx
    from decimal import Decimal
    from api.aml_service.repo import PostgrestRepo

    repo = PostgrestRepo("https://example.invalid", "svc")
    repo._client = httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, content=b'[{"amount": 1000000000000000.0001}]')))
    assert repo.call("aml_x", {})[0]["amount"] == Decimal("1000000000000000.0001")


def test_alert_time_does_not_depend_on_the_api_hosts_clock(svc, monkeypatch):
    """Gemini round 2 HIGH: an API clock ahead of the database used to make every alert fail (as_of > now())."""
    client, _, admin, _, key = svc
    real_datetime = ingest_mod.datetime

    class AheadClock(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime.now(tz) + timedelta(minutes=10)

    monkeypatch.setattr(ingest_mod, "datetime", AheadClock)

    def fake_score(tx_rows, hist_rows, model, **_):
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": True, "risk_probability": 0.9, "risk_band": "High",
             "risk_score": 90.0, "reasons": []} for r in tx_rows]}

    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    r = _post(client, key, [_tx("SKEW")])
    assert r.status_code == 201, r.text
    assert r.json()["alerts_created"] == 1


# -- review round 3 --------------------------------------------------------------------------------
def test_each_account_group_has_its_own_history_cap(svc, monkeypatch):
    client, _, _, _, key = svc
    a_hist = [_tx(f"A{i}", minutes_ago=600 + i, from_account="AA", to_account="AB") for i in range(3)]
    z_hist = [_tx(f"Z{i}", minutes_ago=100 + i, from_account="ZA", to_account="ZB") for i in range(10)]
    assert _post(client, key, a_hist + z_hist).status_code == 201
    monkeypatch.setattr(ingest_mod, "MAX_HISTORY_ROWS", 3)
    calls = []

    def fake_score(tx_rows, hist_rows, model, **_):
        calls.append(({r["tx_id"] for r in tx_rows}, sorted(r["tx_id"] for r in hist_rows)))
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": False, "risk_probability": 0.1, "risk_band": "Low",
             "risk_score": 10.0, "reasons": []} for r in tx_rows]}

    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    _post(client, key, [_tx("A_NEW", minutes_ago=5, from_account="AA", to_account="AB"),
                        _tx("Z_NEW", minutes_ago=1, from_account="ZA", to_account="ZB")])
    assert len(calls) == 1 and calls[0][0] == {"A_NEW", "Z_NEW"}
    # Each group keeps its own newest rows: Z's 10 newer rows never push A's history out.
    assert calls[0][1] == ["A0", "A1", "A2", "Z0", "Z1", "Z2"]


def test_batch_times_are_stamped_after_the_lock_in_seq_order(svc, pg_db):
    client, repo, admin, tenant, key = svc
    late_starter = psycopg.connect(pg_db)
    late_starter.execute("set role service_role")
    late_starter.execute("select now()")
    _post(client, key, [_tx("B1", minutes_ago=30)])
    rows = [_tx("A1", minutes_ago=40)]
    late_starter.execute("select aml_ingest_batch(%s, %s, %s, 'api', %s::jsonb)",
                         (tenant, str(uuid.uuid4()), ingest_mod.payload_sha256(rows), json.dumps(rows)))
    late_starter.commit()
    late_starter.close()
    batches = admin.execute("select seq, created_at from ingest_batches order by seq").fetchall()
    assert batches[0][1] <= batches[1][1]  # later seq, later stamp, even though its SQL transaction began first
    assert admin.execute("select bool_and(t.received_at = b.created_at) from transactions t "
                         "join ingest_batches b on b.id = t.batch_id").fetchone()[0]


def test_direct_rpc_callers_cannot_store_fractional_seconds(svc):
    _, repo, admin, tenant, _ = svc
    rows = [{**_tx("FR"), "ts": "2026-12-01T09:00:00.500+07:00"}]
    from api.aml_service.repo import RepoError
    with pytest.raises(RepoError) as exc:
        repo.call("aml_ingest_batch", {"p_tenant_id": tenant, "p_idempotency_key": str(uuid.uuid4()),
                                       "p_payload_sha256": ingest_mod.payload_sha256(rows), "p_source": "api", "p_rows": rows})
    assert exc.value.status == 422 and _count(admin) == 0


def test_many_disjoint_groups_need_few_rpcs_and_one_scoring_call(svc, monkeypatch):
    """Gemini round 3 HIGH: per-group scoring must not mean one RPC and one scoring session per group."""
    client, repo, _, _, key = svc
    rpc_calls, score_calls = [], []
    real_call = repo.call

    def counting_call(fn, args):
        rpc_calls.append(fn)
        return real_call(fn, args)

    def fake_score(tx_rows, hist_rows, model, **_):
        score_calls.append(len(tx_rows))
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": False, "risk_probability": 0.1, "risk_band": "Low",
             "risk_score": 10.0, "reasons": []} for r in tx_rows]}

    monkeypatch.setattr(repo, "call", counting_call)
    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    rows = [_tx(f"D{i}", minutes_ago=5, from_account=f"S{i}", to_account=f"R{i}") for i in range(200)]
    body = _post(client, key, rows).json()
    assert body["scored"] == 200 and score_calls == [200]
    assert rpc_calls.count("aml_read_account_history") <= 2


# -- T3 follow-up ----------------------------------------------------------------------------------
@pytest.mark.parametrize("over", [{"ts": "0001-01-03T00:00:00+00:00"}, {"ts": "1969-12-31T23:59:59Z"},
                                  {"ts": "2026-12-01T09:00:00.0000001+07:00"}, {"counterparty_name": "Nguyen\x00Van A"}])
def test_early_nanosecond_and_nul_rows_are_422_before_anything_is_stored(svc, over):
    client, _, admin, _, key = svc
    r = _post(client, key, [_tx("OK"), _tx("BAD", **over)])
    assert r.status_code == 422, r.text
    assert _count(admin) == 0 and _count(admin, "ingest_batches") == 0


def test_a_csv_over_the_row_limit_is_413_and_a_wrong_content_type_415(svc):
    client, _, admin, _, key = svc
    h = {"X-API-Key": key, "Idempotency-Key": str(uuid.uuid4()), "Content-Type": "text/csv"}
    body = "external_id,ts,from_account,to_account,amount,currency\n" + "".join(
        f"C{i},2026-12-01T09:00:00+07:00,A,B,1,VND\n" for i in range(ingest_mod.MAX_BATCH_ROWS + 1))
    r = client.post("/api/v1/transactions/csv", content=body, headers=h)
    assert r.status_code == 413, r.text
    r = client.post("/api/v1/transactions/csv", content=body, headers={**h, "Content-Type": "application/json"})
    assert r.status_code == 415, r.text
    assert _count(admin) == 0 and _count(admin, "ingest_batches") == 0


def test_psycopg_repo_replaces_a_closed_connection(pg_db):
    repo = PsycopgRepo(pg_db)
    try:
        repo._conn.close()
        tenant = repo.call("aml_create_tenant", {"p_name": "after-close", "p_base_currency": "VND"})
        assert tenant
        # The new connection runs as service_role again.
        assert repo._conn.execute("select current_user").fetchone()[0] == "service_role"
    finally:
        repo.close()


def test_psycopg_repo_recovers_after_the_server_drops_the_connection(pg_db):
    from api.aml_service.repo import RepoError

    repo = PsycopgRepo(pg_db)
    admin = psycopg.connect(pg_db, autocommit=True)
    try:
        pid = repo._conn.info.backend_pid
        admin.execute("select pg_terminate_backend(%s)", (pid,))
        with pytest.raises(RepoError) as exc:
            repo.call("aml_create_tenant", {"p_name": "lost", "p_base_currency": "VND"})
        assert exc.value.status == 503
        assert repo.call("aml_create_tenant", {"p_name": "back", "p_base_currency": "VND"})
        assert repo._conn.info.backend_pid != pid
        assert repo._conn.execute("select current_user").fetchone()[0] == "service_role"
    finally:
        admin.close()
        repo.close()


def _feature_capture(monkeypatch):
    """Record the feature rows the real scorer computes (tuples in, feature matrix out)."""
    from pipeline.tx_features import FEATURE_NAMES

    real = scorer.compute_features_from_rows
    captured = []

    def spy(rows, *a, **kw):
        row_ids, X = real(rows, *a, **kw)
        captured.append({r[0]: dict(zip(FEATURE_NAMES, X[list(row_ids).index(r[0])])) for r in rows})
        return row_ids, X

    monkeypatch.setattr(scorer, "compute_features_from_rows", spy)
    return captured


def test_history_across_a_utc_offset_change_uses_utc_order_and_local_hour(svc, monkeypatch):
    """Europe/Berlin leaves CEST (+02:00) for CET (+01:00) at 2026-10-25T01:00:00Z.

    H at 00:30Z is 02:30 local; T at 01:10Z is 02:10 local. In local wall time T would come before H
    and H would not count in T's windows; in UTC H is 40 minutes earlier and must count.
    """
    client, _, _, _, key = svc
    monkeypatch.setenv("AML_LOCAL_TZ", "Europe/Berlin")
    acc = {"from_account": "DST-A", "to_account": "DST-B", "payment_format": "ACH"}
    assert _post(client, key, [_tx("H", ts="2026-10-25T00:30:00+00:00", **acc)]).status_code == 201
    captured = _feature_capture(monkeypatch)
    body = _post(client, key, [_tx("T", ts="2026-10-25T01:10:00+00:00", **acc)]).json()
    assert body["scored"] == 1 and body["history_rows"] == 1
    feats = captured[-1]
    target = [f for f in feats.values() if f["src_out_cnt_1h"] == max(v["src_out_cnt_1h"] for v in feats.values())]
    assert len(feats) == 2 and len(target) == 1
    t = target[0]
    assert t["hour_of_day"] == 2  # 01:10Z is 02:10 CET
    # H counts in T's one-hour window: T sees two outgoing transactions from DST-A (itself and H).
    assert t["src_out_cnt_1h"] == 2 and t["dst_in_cnt_1h"] == 2


def test_a_clean_batch_does_not_read_the_batch_time(svc, monkeypatch):
    client, repo, _, _, key = svc
    calls = []
    real_call = repo.call

    def counting_call(fn, args):
        calls.append(fn)
        return real_call(fn, args)

    def fake_score(tx_rows, hist_rows, model, **_):
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": r["tx_id"] == "HOT", "risk_probability": 0.9, "risk_band": "High",
             "risk_score": 90.0, "reasons": []} for r in tx_rows]}

    monkeypatch.setattr(repo, "call", counting_call)
    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    assert _post(client, key, [_tx("COLD")]).status_code == 201
    # Only the sanctions step reads it for a clean batch; scoring no longer does.
    assert calls.count("aml_batch_received_at") == 1
    calls.clear()
    assert _post(client, key, [_tx("HOT", minutes_ago=5)]).json()["alerts_created"] == 1
    assert calls.count("aml_batch_received_at") == 2


def test_rows_the_model_cannot_use_never_crowd_out_usable_history(svc, monkeypatch):
    client, repo, _, _, key = svc
    usable = [_tx(f"OK{i}", minutes_ago=600 + i, payment_format="ACH") for i in range(3)]
    # Newer, on the same accounts, but unusable: an unsupported format, or an amount beyond the model.
    unusable = [_tx(f"NF{i}", minutes_ago=100 + i, payment_format="Zelle") for i in range(6)]
    unusable += [_tx(f"BIG{i}", minutes_ago=200 + i, amount="2000000000000000") for i in range(5)]
    assert _post(client, key, usable + unusable).status_code == 201
    monkeypatch.setattr(ingest_mod, "HISTORY_PAGE", 4)
    monkeypatch.setattr(ingest_mod, "HISTORY_FETCH_CAP", 3)
    monkeypatch.setattr(ingest_mod, "MAX_HISTORY_SCAN_FACTOR", 10)
    seen, reads = {}, []
    real_call = repo.call

    def counting_call(fn, args):
        reads.append(fn)
        return real_call(fn, args)

    def fake_score(tx_rows, hist_rows, model, **_):
        seen["hist"] = sorted(r["tx_id"] for r in hist_rows)
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": False, "risk_probability": 0.1, "risk_band": "Low",
             "risk_score": 10.0, "reasons": []} for r in tx_rows]}

    monkeypatch.setattr(repo, "call", counting_call)
    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    body = _post(client, key, [_tx("NEW", minutes_ago=1)]).json()
    assert seen["hist"] == ["OK0", "OK1", "OK2"]
    assert body["history_rows"] == 3 and not body["history_truncated"]
    assert reads.count("aml_read_account_history") == 4  # 15 rows (NEW + 14 stored) in pages of 4


def test_a_fourth_usable_row_still_reports_the_cap(svc, monkeypatch):
    client, _, _, _, key = svc
    rows = [_tx(f"OK{i}", minutes_ago=600 + i) for i in range(4)] + [_tx(f"NF{i}", minutes_ago=100 + i, payment_format="Zelle") for i in range(5)]
    assert _post(client, key, rows).status_code == 201
    monkeypatch.setattr(ingest_mod, "HISTORY_PAGE", 4)
    monkeypatch.setattr(ingest_mod, "HISTORY_FETCH_CAP", 3)
    seen = {}

    def fake_score(tx_rows, hist_rows, model, **_):
        seen["hist"] = sorted(r["tx_id"] for r in hist_rows)
        return {"model": {"version": "t", "threshold": 0.5}, "results": [
            {"tx_id": r["tx_id"], "flagged": False, "risk_probability": 0.1, "risk_band": "Low",
             "risk_score": 10.0, "reasons": []} for r in tx_rows]}

    monkeypatch.setattr(scorer, "score_transactions", fake_score)
    body = _post(client, key, [_tx("NEW", minutes_ago=1)]).json()
    assert seen["hist"] == ["OK0", "OK1", "OK2"] and body["history_truncated"]  # newest three usable rows


def test_the_number_of_rows_read_is_bounded_and_reported(svc, monkeypatch):
    client, _, _, _, key = svc
    rows = [_tx(f"OK{i}", minutes_ago=600 + i) for i in range(2)] + [_tx(f"NF{i}", minutes_ago=100 + i, payment_format="Zelle") for i in range(8)]
    assert _post(client, key, rows).status_code == 201
    monkeypatch.setattr(ingest_mod, "HISTORY_PAGE", 4)
    monkeypatch.setattr(ingest_mod, "HISTORY_FETCH_CAP", 3)
    monkeypatch.setattr(ingest_mod, "MAX_HISTORY_SCAN_FACTOR", 2)  # read at most 6 rows
    body = _post(client, key, [_tx("NEW", minutes_ago=1)]).json()
    assert body["history_rows"] == 0 and body["history_truncated"]
