"""Case-management API end to end: FastAPI -> PsycopgRepo (service_role) -> the real migrations on PG16."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from api.aml_service import auth  # noqa: E402
from api.aml_service.ingest import payload_sha256  # noqa: E402
from api.aml_service.repo import PsycopgRepo, set_repo  # noqa: E402
from api.main import app  # noqa: E402


@pytest.fixture()
def env(pg_db):
    repo = PsycopgRepo(pg_db)
    set_repo(repo)
    admin = psycopg.connect(pg_db, autocommit=True)
    tenant = str(repo.call("aml_create_tenant", {"p_name": "neoviet", "p_base_currency": "VND"}))
    other = str(repo.call("aml_create_tenant", {"p_name": "other", "p_base_currency": "VND"}))
    users = {name: str(uuid.uuid4()) for name in ("analyst", "reviewer", "analyst2", "outsider", "other_member")}
    for name, role in (("analyst", "analyst"), ("reviewer", "reviewer"), ("analyst2", "analyst")):
        repo.call("aml_add_member", {"p_tenant_id": tenant, "p_user_id": users[name], "p_role": role})
    repo.call("aml_add_member", {"p_tenant_id": other, "p_user_id": users["other_member"], "p_role": "reviewer"})

    def verify(token: str) -> str:
        if token not in users:
            raise HTTPException(status_code=401, detail="Invalid or expired sign-in token.")
        return users[token]

    auth.set_verifier(verify)
    ts = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
    rows = [{"external_id": f"T{i}", "ts": ts, "from_account": "ACC-1", "to_account": f"P{i}", "amount": "1000000",
             "currency": "VND", "payment_format": "ACH", "counterparty_name": f"Party {i}"} for i in range(3)]
    batch = repo.call("aml_ingest_batch", {"p_tenant_id": tenant, "p_idempotency_key": str(uuid.uuid4()),
                                           "p_payload_sha256": payload_sha256(rows), "p_source": "api", "p_rows": rows})
    now = repo.call("aml_batch_received_at", {"p_tenant_id": tenant, "p_batch_id": batch["batch_id"]}).isoformat()  # database clock
    alerts = [{"source": "typology", "dedupe_key": f"fan_out:ACC-1:{i}", "severity": "high", "account": "ACC-1",
               "tx_external_ids": [f"T{i}"], "reasons": ["fan_out"], "as_of": now} for i in range(3)]
    created = repo.call("aml_upsert_alerts", {"p_tenant_id": tenant, "p_alerts": alerts})["created"]
    with TestClient(app) as client:
        yield client, admin, tenant, other, users, [str(a) for a in created], batch
    auth.set_verifier(None)
    set_repo(None)
    repo.close()
    admin.close()


def _h(user: str) -> dict:
    return {"Authorization": f"Bearer {user}"}


def _rev(admin, case_id):
    return admin.execute("select revision from cases where id = %s", (case_id,)).fetchone()[0]


def test_requests_need_a_valid_sign_in(env):
    client, _, tenant, *_ = env
    assert client.get(f"/api/v1/tenants/{tenant}/alerts").status_code == 401
    assert client.get(f"/api/v1/tenants/{tenant}/alerts", headers=_h("nobody")).status_code == 401


def test_me_lists_only_the_users_memberships(env):
    client, _, tenant, other, *_ = env
    body = client.get("/api/v1/me", headers=_h("analyst")).json()
    assert [m["tenant_id"] for m in body["memberships"]] == [tenant] and body["memberships"][0]["role"] == "analyst"


@pytest.mark.parametrize("path", ["alerts", "cases"])
def test_non_members_and_members_of_other_tenants_get_403(env, path):
    client, _, tenant, *_ = env
    for who in ("outsider", "other_member"):
        assert client.get(f"/api/v1/tenants/{tenant}/{path}", headers=_h(who)).status_code == 403


def test_the_full_case_flow_with_four_eyes(env):
    client, admin, tenant, _, users, alerts, _ = env
    page = client.get(f"/api/v1/tenants/{tenant}/alerts?status=open", headers=_h("analyst")).json()
    assert sorted(a["id"] for a in page["items"]) == sorted(alerts)
    r = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"),
                    json={"alert_ids": alerts[:2], "title": "Fan-out from ACC-1"})
    assert r.status_code == 201, r.text
    case = r.json()["case_id"]
    detail = client.get(f"/api/v1/tenants/{tenant}/cases/{case}", headers=_h("analyst")).json()
    assert {t["external_id"] for t in detail["transactions"]} == {"T0", "T1"}
    rev = client.post(f"/api/v1/tenants/{tenant}/cases/{case}/notes", headers=_h("analyst"),
                      json={"note": "Called the customer", "expected_revision": _rev(admin, case)}).json()["revision"]
    rev = client.post(f"/api/v1/tenants/{tenant}/cases/{case}/propose", headers=_h("analyst"),
                      json={"decision": "str_filed", "reason": "Structuring across new payees", "expected_revision": rev}).json()["revision"]
    # The proposer, another analyst and a stale revision are all refused.
    assert client.post(f"/api/v1/tenants/{tenant}/cases/{case}/review", headers=_h("analyst"),
                       json={"action": "approve", "reason": "Approving my own case", "expected_revision": rev}).status_code == 403
    assert client.post(f"/api/v1/tenants/{tenant}/cases/{case}/review", headers=_h("analyst2"),
                       json={"action": "approve", "reason": "Analyst cannot approve", "expected_revision": rev}).status_code == 403
    assert client.post(f"/api/v1/tenants/{tenant}/cases/{case}/review", headers=_h("reviewer"),
                       json={"action": "approve", "reason": "Evidence supports an STR", "expected_revision": rev - 1}).status_code == 409
    r = client.post(f"/api/v1/tenants/{tenant}/cases/{case}/review", headers=_h("reviewer"),
                    json={"action": "approve", "reason": "Evidence supports an STR", "expected_revision": rev})
    assert r.status_code == 200, r.text
    row = admin.execute("select status, decision, decided_by from cases where id = %s", (case,)).fetchone()
    assert row[0] == "closed" and row[1] == "str_filed" and str(row[2]) == users["reviewer"]
    events = [e["event_type"] for e in client.get(f"/api/v1/tenants/{tenant}/cases/{case}", headers=_h("reviewer")).json()["events"]]
    assert events == ["case_opened", "note", "decision_proposed", "case_closed"]


def test_other_tenants_cannot_see_or_touch_a_case(env):
    client, admin, tenant, other, _, alerts, _ = env
    case = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), json={"alert_ids": alerts[:1], "title": "x"}).json()["case_id"]
    assert client.get(f"/api/v1/tenants/{other}/cases/{case}", headers=_h("other_member")).status_code == 404
    assert client.post(f"/api/v1/tenants/{other}/cases/{case}/notes", headers=_h("other_member"),
                       json={"note": "hello", "expected_revision": _rev(admin, case)}).status_code == 404
    assert client.post(f"/api/v1/tenants/{other}/cases", headers=_h("other_member"),
                       json={"alert_ids": alerts[1:2], "title": "steal"}).status_code == 409


@pytest.mark.parametrize("body", [{"alert_ids": [], "title": "x"}, {"alert_ids": ["not-a-uuid"], "title": "x"},
                                  {"alert_ids": [str(uuid.uuid4())], "title": ""}])
def test_invalid_case_requests_are_422_or_409(env, body):
    client, _, tenant, *_ = env
    r = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), json=body)
    assert r.status_code in (409, 422)


def test_case_and_alert_lists_page_with_full_cursors(env):
    client, _, tenant, _, _, alerts, _ = env
    for a in alerts:
        client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), json={"alert_ids": [a], "title": f"c {a[:4]}"})
    first = client.get(f"/api/v1/tenants/{tenant}/cases?limit=2", headers=_h("analyst")).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    cur = first["next_cursor"]
    second = client.get(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"),
                        params={"limit": 2, "before_created_at": cur["before_created_at"], "before_id": cur["before_id"]}).json()
    ids = [c["id"] for c in first["items"] + second["items"]]
    assert len(ids) == len(set(ids)) == 3
    half = client.get(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), params={"before_id": cur["before_id"]})
    assert half.status_code == 422


def test_str_draft_is_labelled_and_lists_the_case_evidence(env):
    client, admin, tenant, _, _, alerts, _ = env
    case = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), json={"alert_ids": alerts[:2], "title": "Fan-out"}).json()["case_id"]
    draft = client.get(f"/api/v1/tenants/{tenant}/cases/{case}/str-draft", headers=_h("analyst")).json()
    assert "Not the official form" in draft["notice"] and draft["decision_is_final"] is False
    assert draft["subject_accounts"] == ["ACC-1"] and {t["external_id"] for t in draft["transactions"]} == {"T0", "T1"}
    md = client.get(f"/api/v1/tenants/{tenant}/cases/{case}/str-draft?format=md", headers=_h("analyst"))
    assert md.status_code == 200 and md.headers["content-type"].startswith("text/markdown") and "| T0 |" in md.text
    assert client.get(f"/api/v1/tenants/{tenant}/cases/{case}/str-draft", headers=_h("outsider")).status_code == 403


def test_postgrest_repo_serializes_uuids_and_uuid_lists():
    """Gemini round 1 HIGH: FastAPI passes uuid.UUID values; PostgREST calls must not crash on them."""
    import httpx
    from decimal import Decimal
    from api.aml_service.repo import PostgrestRepo

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json="ok")

    repo = PostgrestRepo("https://example.invalid", "svc")
    repo._client = httpx.Client(transport=httpx.MockTransport(handler), headers=repo._client.headers)
    t, a = uuid.uuid4(), uuid.uuid4()
    repo.call("aml_case_open", {"p_tenant_id": t, "p_alert_ids": [a], "p_amount": Decimal("1.5"), "p_title": "x"})
    assert seen == {"p_tenant_id": str(t), "p_alert_ids": [str(a)], "p_amount": "1.5", "p_title": "x"}


def test_a_case_with_more_than_1000_transactions_still_loads(env):
    """dot round 2 HIGH: the transaction read takes 1,000 ids per call; a bigger case must still load."""
    client, admin, tenant, _, users, _, _ = env
    from api.aml_service.repo import get_repo
    repo = get_repo()
    ts = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(microsecond=0).isoformat()
    rows = [{"external_id": f"BIG{i:05d}", "ts": ts, "from_account": "ACC-9", "to_account": f"Q{i}", "amount": "10",
             "currency": "VND", "payment_format": "ACH"} for i in range(1200)]
    b = repo.call("aml_ingest_batch", {"p_tenant_id": tenant, "p_idempotency_key": str(uuid.uuid4()),
                                       "p_payload_sha256": payload_sha256(rows), "p_source": "api", "p_rows": rows})
    as_of = repo.call("aml_batch_received_at", {"p_tenant_id": tenant, "p_batch_id": b["batch_id"]}).isoformat()
    alert = repo.call("aml_upsert_alerts", {"p_tenant_id": tenant, "p_alerts": [{
        "source": "typology", "dedupe_key": "fan_out:ACC-9:big", "severity": "high", "account": "ACC-9",
        "tx_external_ids": [r["external_id"] for r in rows], "reasons": ["fan_out"], "as_of": as_of}]})["created"][0]
    case = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), json={"alert_ids": [str(alert)], "title": "big"}).json()["case_id"]
    detail = client.get(f"/api/v1/tenants/{tenant}/cases/{case}", headers=_h("analyst"))
    assert detail.status_code == 200 and len(detail.json()["transactions"]) == 1200
    assert client.get(f"/api/v1/tenants/{tenant}/cases/{case}/str-draft?format=md", headers=_h("analyst")).status_code == 200


def test_malformed_bearer_tokens_are_401_not_500():
    for header in ("Bearer t\u00f6ken", "Bearer a b", "Bearer abc\x7f", "Bearer \t"):
        with pytest.raises(HTTPException) as exc:
            auth.user_from_authorization(header)
        assert exc.value.status_code == 401


@pytest.mark.parametrize("revision", [0, 2_147_483_648, -1])
def test_out_of_range_revisions_are_422(env, revision):
    client, _, tenant, _, _, alerts, _ = env
    case = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), json={"alert_ids": alerts[:1], "title": "x"}).json()["case_id"]
    r = client.post(f"/api/v1/tenants/{tenant}/cases/{case}/notes", headers=_h("analyst"),
                    json={"note": "hello", "expected_revision": revision})
    assert r.status_code == 422


def test_str_draft_keeps_returned_proposals_and_escapes_markdown_cells(env):
    client, admin, tenant, _, _, _, _ = env
    repo_rows = [{"external_id": "X|1", "ts": (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat(),
                  "from_account": "ACC-9", "to_account": "P|9", "amount": "5", "currency": "VND", "payment_format": "ACH",
                  "counterparty_name": "Pipe | Co\nLine two"}]
    from api.aml_service.repo import get_repo
    repo = get_repo()
    batch = repo.call("aml_ingest_batch", {"p_tenant_id": tenant, "p_idempotency_key": str(uuid.uuid4()),
                                           "p_payload_sha256": payload_sha256(repo_rows), "p_source": "api", "p_rows": repo_rows})
    now = repo.call("aml_batch_received_at", {"p_tenant_id": tenant, "p_batch_id": batch["batch_id"]}).isoformat()
    alert = repo.call("aml_upsert_alerts", {"p_tenant_id": tenant, "p_alerts": [
        {"source": "typology", "dedupe_key": "fan_out:ACC-9:x", "severity": "high", "account": "ACC-9",
         "tx_external_ids": ["X|1"], "reasons": ["fan_out"], "as_of": now}]})["created"][0]
    case = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"),
                       json={"alert_ids": [str(alert)], "title": "Pipes\nand lines"}).json()["case_id"]
    rev = client.post(f"/api/v1/tenants/{tenant}/cases/{case}/propose", headers=_h("analyst"),
                      json={"decision": "no_action", "reason": "Looks like payroll", "expected_revision": _rev(admin, case)}).json()["revision"]
    r = client.post(f"/api/v1/tenants/{tenant}/cases/{case}/review", headers=_h("reviewer"),
                    json={"action": "return", "reason": "Payroll claim needs evidence", "expected_revision": rev})
    assert r.status_code == 200, r.text

    draft = client.get(f"/api/v1/tenants/{tenant}/cases/{case}/str-draft", headers=_h("analyst")).json()
    assert [(h["event"], h["reason"]) for h in draft["proposal_history"]] == [
        ("decision_proposed", "Looks like payroll"), ("proposal_returned", "Payroll claim needs evidence")]
    md = client.get(f"/api/v1/tenants/{tenant}/cases/{case}/str-draft?format=md", headers=_h("analyst")).text
    assert "# STR draft: Pipes\\nand lines\n" in md
    assert "(returned for rework; no current proposal)" in md and "Payroll claim needs evidence" in md
    row = next(line for line in md.splitlines() if line.startswith("| X"))
    assert row.replace("\\|", "").count("|") == 7  # six columns, data pipes escaped
    assert "Pipe \\| Co\\nLine two" in row


# -- review round 3 --------------------------------------------------------------------------------
def test_str_export_is_403_once_membership_is_revoked(env):
    client, admin, tenant, _, users, alerts, _ = env
    case = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), json={"alert_ids": alerts[:1], "title": "x"}).json()["case_id"]
    admin.execute("delete from tenant_members where user_id = %s", (users["analyst"],))
    for fmt in ("json", "md"):
        assert client.get(f"/api/v1/tenants/{tenant}/cases/{case}/str-draft?format={fmt}", headers=_h("analyst")).status_code == 403


def test_a_short_transaction_chunk_is_503_never_partial_evidence(env, monkeypatch):
    from api.aml_service import cases
    client, _, tenant, _, _, alerts, _ = env
    case = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), json={"alert_ids": alerts[:2], "title": "x"}).json()["case_id"]
    real = cases._call

    def drop_one(fn, args):
        out = real(fn, args)
        return out[:-1] if fn == "aml_read_transactions" else out

    monkeypatch.setattr(cases, "_call", drop_one)
    for path in ("", "/str-draft", "/str-draft?format=md"):
        assert client.get(f"/api/v1/tenants/{tenant}/cases/{case}{path}", headers=_h("analyst")).status_code == 503


def test_whitespace_only_reasons_are_422_and_change_nothing(env):
    client, admin, tenant, *_rest = env
    alerts = _rest[2]
    case = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), json={"alert_ids": alerts[:1], "title": "x"}).json()["case_id"]
    rev = _rev(admin, case)
    r = client.post(f"/api/v1/tenants/{tenant}/cases/{case}/propose", headers=_h("analyst"),
                    json={"decision": "no_action", "reason": "\t\n\t\n\t\n\t\n\t\n\t\n", "expected_revision": rev})
    assert r.status_code == 422 and _rev(admin, case) == rev


def test_markdown_keeps_ids_that_differ_only_in_whitespace_distinct_and_quotes_narratives(env):
    from api.aml_service.cases import _md, _one_line
    assert _one_line("tx\t") != _one_line("tx") and _one_line("a\u00a0b") == "a\\u00a0b"
    draft = {"case": {"title": "t", "id": "c", "status": "open", "revision": 1, "proposed_decision": None,
                      "proposal_reason": "## Fake section\nmore", "decision_reason": None},
             "notice": "n", "reporting_tenant": "r", "subject_accounts": [], "grounds": [],
             "transactions": [], "proposal_history": [], "timeline": []}
    md = _md(draft)
    assert "\n## Fake section" not in md and "> \\#\\# Fake section" in md


# -- T5 follow-up ----------------------------------------------------------------------------------
def _open_case(client, tenant, alerts, who="analyst"):
    return client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h(who),
                       json={"alert_ids": alerts[:1], "title": "x"}).json()["case_id"]


def test_a_case_is_assigned_only_to_members_of_its_tenant(env):
    client, admin, tenant, _, users, alerts, _ = env
    url = f"/api/v1/tenants/{tenant}/cases/{_open_case(client, tenant, alerts)}"
    case = url.rsplit("/", 1)[1]
    for stranger in ("outsider", "other_member"):
        r = client.post(f"{url}/assign", headers=_h("analyst"),
                        json={"assignee": users[stranger], "expected_revision": _rev(admin, case)})
        assert r.status_code == 422 and "not a member" in r.json()["detail"]
    rev = _rev(admin, case)
    r = client.post(f"{url}/assign", headers=_h("analyst"), json={"assignee": users["analyst2"], "expected_revision": rev})
    assert r.status_code == 200 and r.json()["revision"] == rev + 1
    assert str(admin.execute("select assigned_to from cases where id = %s", (case,)).fetchone()[0]) == users["analyst2"]


@pytest.mark.parametrize("action", ["approve", "return"])
def test_a_reviewer_who_proposed_cannot_review_their_own_proposal(env, action):
    client, admin, tenant, _, _, alerts, _ = env
    case = _open_case(client, tenant, alerts, "reviewer")
    url = f"/api/v1/tenants/{tenant}/cases/{case}"
    rev = client.post(f"{url}/propose", headers=_h("reviewer"), json={
        "decision": "no_action", "reason": "Looks like payroll", "expected_revision": _rev(admin, case)}).json()["revision"]
    r = client.post(f"{url}/review", headers=_h("reviewer"),
                    json={"action": action, "reason": "Reviewing my own case", "expected_revision": rev})
    assert r.status_code == 403
    assert admin.execute("select status, revision from cases where id = %s", (case,)).fetchone() == ("under_review", rev)


def test_text_with_a_nul_character_is_422_not_503(env):
    client, admin, tenant, _, _, alerts, _ = env
    assert client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"),
                       json={"alert_ids": alerts[:1], "title": "a\x00b"}).status_code == 422
    case = _open_case(client, tenant, alerts)
    url, rev = f"/api/v1/tenants/{tenant}/cases/{case}", _rev(admin, case)
    assert client.post(f"{url}/notes", headers=_h("analyst"),
                       json={"note": "a\x00b", "expected_revision": rev}).status_code == 422
    assert client.post(f"{url}/propose", headers=_h("analyst"), json={
        "decision": "no_action", "reason": "long enough\x00 reason", "expected_revision": rev}).status_code == 422
    assert _rev(admin, case) == rev
