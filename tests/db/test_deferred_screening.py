"""Background sanctions screening of large batches (AML_INLINE_SCREEN_MAX_NAMES, batch_screening_queue)."""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient  # noqa: E402

from api.aml_service import screening, screening_worker  # noqa: E402
from api.aml_service.repo import PsycopgRepo, RepoError, set_repo  # noqa: E402
from api.main import app  # noqa: E402
from tests.db.test_screening_api import listed_name  # noqa: E402,F401  (module fixture)

CLEAN = ["Cong ty TNHH Banh Mi Ngon", "Nguyen Van Binh Logistics", "Tran Thi Mai Export", "Pho Ha Noi Trading"]


class Svc:
    def __init__(self, url, client, admin, repo):
        self.url, self.client, self.admin, self.repo = url, client, admin, repo
        self.keys: dict[str, str] = {}

    def tenant(self, name: str) -> tuple[str, str]:
        tenant = str(self.repo.call("aml_create_tenant", {"p_name": name, "p_base_currency": "VND"}))
        prefix = secrets.token_hex(4)
        key = f"amlk_{prefix}_{secrets.token_urlsafe(24)}"
        self.repo.call("aml_create_api_key", {"p_tenant_id": tenant, "p_prefix": prefix,
                                              "p_key_sha256": hashlib.sha256(key.encode()).hexdigest(), "p_label": "t"})
        return tenant, key

    def post(self, key, rows, idem=None):
        return self.client.post("/api/v1/transactions", content=json.dumps({"transactions": rows}),
                                headers={"X-API-Key": key, "Idempotency-Key": idem or str(uuid.uuid4()),
                                         "Content-Type": "application/json"})

    def one(self, q, *a):
        return self.admin.execute(q, a).fetchone()[0]


@pytest.fixture()
def svc(pg_db, monkeypatch):
    monkeypatch.setenv("AML_INLINE_SCREEN_MAX_NAMES", "2")
    repo = PsycopgRepo(pg_db)
    set_repo(repo)
    admin = psycopg.connect(pg_db, autocommit=True)
    with TestClient(app) as client:
        yield Svc(pg_db, client, admin, repo)
    set_repo(None)
    repo.close()
    admin.close()


def _tx(ext, name, **over):
    ts = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
    row = {"external_id": ext, "ts": ts, "from_account": f"ACC-{ext}", "to_account": "ACC-2", "amount": "5000000",
           "currency": "VND", "payment_format": "Wire", "counterparty_name": name, "counterparty_country": "VN"}
    row.update(over)
    return row


def _big(prefix, listed):
    """Five rows, four distinct names (one listed): above a threshold of 2."""
    return [_tx(f"{prefix}1", listed), _tx(f"{prefix}2", CLEAN[0]), _tx(f"{prefix}3", CLEAN[1]),
            _tx(f"{prefix}4", CLEAN[2]), _tx(f"{prefix}5", listed)]


def _run(svc, **kw):
    repo = PsycopgRepo(svc.url)
    try:
        return screening_worker.run(repo, **kw)
    finally:
        repo.close()


# -- routing and response shape --------------------------------------------------------------------
def test_at_the_threshold_screening_stays_inline(svc, listed_name):
    _, key = svc.tenant("inline")
    r = svc.post(key, [_tx("I1", listed_name), _tx("I2", CLEAN[0]), _tx("I3", listed_name)])
    assert r.status_code == 201, r.text
    s = r.json()["sanctions"]
    assert s["status"] == "done" and s["names_screened"] == 3 and s["hits"] >= 2
    assert svc.one("select count(*) from batch_screening_queue") == 0
    assert svc.one("select count(*) from batch_screenings") == 2


def test_above_the_threshold_the_batch_is_stored_scored_and_queued(svc, listed_name, monkeypatch):
    _, key = svc.tenant("deferred")
    calls = []
    real = screening.snapshot
    monkeypatch.setattr(screening, "snapshot", lambda: calls.append(1) or real())
    r = svc.post(key, _big("D", listed_name))
    assert r.status_code == 201, r.text
    body = r.json()
    s = body["sanctions"]
    assert s["status"] == "pending" and s["distinct_names"] == 4 and s["rows_to_screen"] == 5
    assert s["already_screened"] is False and s["enqueued_at"] and "background" in s["message"]
    assert "hits" not in s and calls == []  # nothing screened in the request
    assert body["inserted"] == 5 and body["scored"] == 5  # the model still scored the batch
    assert svc.one("select count(*) from transactions") == 5
    assert svc.one("select count(*) from batch_screenings") == 0
    assert svc.one("select count(*) from alerts where source = 'sanctions'") == 0
    assert svc.one("select distinct_names from batch_screening_queue where batch_id = %s", body["batch_id"]) == 4


def test_a_misconfigured_threshold_fails_before_anything_is_stored(svc, monkeypatch):
    _, key = svc.tenant("bad-env")
    monkeypatch.setenv("AML_INLINE_SCREEN_MAX_NAMES", "lots")
    r = svc.post(key, [_tx("X1", CLEAN[0])])
    assert r.status_code == 503 and "AML_INLINE_SCREEN_MAX_NAMES" in r.text
    assert svc.one("select count(*) from ingest_batches") == 0


def test_duplicates_only_count_newly_stored_rows(svc, listed_name):
    """A replay-free resend of rows already stored inserts nothing, so it has no names to defer."""
    _, key = svc.tenant("dups")
    rows = [_tx("U1", CLEAN[0]), _tx("U2", CLEAN[1])]
    assert svc.post(key, rows).json()["sanctions"]["status"] == "done"
    again = svc.post(key, rows + [_tx("U3", CLEAN[2])]).json()["sanctions"]  # 1 new name: inline
    assert again["status"] == "done" and again["names_screened"] == 1


# -- replays ---------------------------------------------------------------------------------------
def test_a_replay_reports_pending_until_the_worker_finishes_then_the_record(svc, listed_name, monkeypatch):
    _, key = svc.tenant("replay")
    rows, idem = _big("R", listed_name), str(uuid.uuid4())
    first = svc.post(key, rows, idem).json()
    calls = []
    real = screening.snapshot

    def counting():
        calls.append(1)
        return real()

    monkeypatch.setattr(screening, "snapshot", counting)
    r = svc.post(key, rows, idem)
    assert r.status_code == 200 and r.json()["replayed"] and r.json()["sanctions"]["status"] == "pending"
    assert calls == []  # a replay never screens a queued batch itself
    # Even if the threshold were raised meanwhile, the queued batch stays with the worker.
    monkeypatch.setenv("AML_INLINE_SCREEN_MAX_NAMES", "5000")
    assert svc.post(key, rows, idem).json()["sanctions"]["status"] == "pending" and calls == []

    summary = _run(svc)
    assert summary["screened"] == 1 and summary["errors"] == 0 and calls == [1]
    done = summary["runs"][0]
    assert done["batch_id"] == first["batch_id"] and done["hits"] >= 2 and done["alerts_created"] == done["hits"]
    after = svc.post(key, rows, idem).json()["sanctions"]
    assert after["status"] == "done" and after["already_screened"] and after["hits"] == done["hits"]
    assert after["names_screened"] == 5 and after["list_versions"] == done["list_versions"]
    assert calls == [1]


def test_a_replay_never_rescreens_with_a_newer_snapshot(svc, listed_name, monkeypatch):
    _, key = svc.tenant("snap")
    rows, idem = _big("N", listed_name), str(uuid.uuid4())
    svc.post(key, rows, idem)
    first = _run(svc)["runs"][0]
    _, manifest = screening.snapshot()

    class NoHits:
        def screen(self, name):
            return []

    monkeypatch.setattr(screening, "snapshot", lambda: (NoHits(), {**manifest, "versions": {"OFAC_SDN": "X", "UN": "Y"}}))
    again = svc.post(key, rows, idem).json()["sanctions"]
    assert again["list_versions"] == first["list_versions"] and again["hits"] == first["hits"]
    assert _run(svc)["batches"] == 0  # nothing left in the queue


# -- worker == inline ------------------------------------------------------------------------------
def _sanctions_alerts(svc, tenant):
    rows = svc.admin.execute(
        "select dedupe_key, account, tx_external_ids, score, severity, reasons, evidence from alerts "
        "where tenant_id = %s and source = 'sanctions' order by dedupe_key", (tenant,)).fetchall()
    out = []
    for dk, acct, txs, score, sev, reasons, ev in rows:
        ev = {k: v for k, v in ev.items() if k != "batch_id"}
        out.append((dk, acct, tuple(txs), float(score), sev, json.dumps(reasons), json.dumps(ev, sort_keys=True)))
    return out


def _versions(svc, tenant):
    return svc.admin.execute(
        "select v.list, v.version, v.sha256, s.names_screened, s.hits from batch_screenings s "
        "join sanctions_list_versions v on v.id = s.list_version_id where s.tenant_id = %s order by v.list",
        (tenant,)).fetchall()


def test_worker_results_are_identical_to_inline_screening(svc, listed_name, monkeypatch):
    t_inline, k_inline = svc.tenant("inline-twin")
    t_bg, k_bg = svc.tenant("background-twin")
    rows = _big("T", listed_name) + [_tx("T6", "  " + CLEAN[3] + " ")]
    monkeypatch.setenv("AML_INLINE_SCREEN_MAX_NAMES", "500")
    inline = svc.post(k_inline, rows).json()["sanctions"]
    monkeypatch.setenv("AML_INLINE_SCREEN_MAX_NAMES", "2")
    assert svc.post(k_bg, rows).json()["sanctions"]["status"] == "pending"
    bg = _run(svc)["runs"][0]
    assert inline["status"] == "done"
    for k in ("names_screened", "hits", "alerts_created", "list_versions"):
        assert bg[k] == inline[k], k
    a_inline, a_bg = _sanctions_alerts(svc, t_inline), _sanctions_alerts(svc, t_bg)
    assert a_inline and [a[:-1] for a in a_inline] == [a[:-1] for a in a_bg]
    # as_of differs (each batch's own received_at); everything else in the evidence is identical.
    assert [json.loads(a[-1]) for a in a_inline] == [json.loads(a[-1]) for a in a_bg]
    assert _versions(svc, t_inline) == _versions(svc, t_bg)
    as_of_bg = svc.one("select min(as_of) from alerts where tenant_id = %s and source = 'sanctions'", t_bg)
    received = svc.one("select created_at from ingest_batches where tenant_id = %s", t_bg)
    assert as_of_bg == received  # point-in-time: the batch's receipt, not the worker's run time


def test_worker_pages_through_batches_larger_than_one_page(svc, monkeypatch):
    _, key = svc.tenant("paged")
    monkeypatch.setattr(screening_worker, "PAGE", 3)
    rows = [_tx(f"P{i:02d}", f"{CLEAN[i % 4]} {i}") for i in range(8)] + [_tx("P99", None)]
    assert svc.post(key, rows).json()["sanctions"]["status"] == "pending"
    run = _run(svc)["runs"][0]
    assert run["status"] == "ok" and run["names_screened"] == 8  # the row without a name is not screened


# -- claims and leases -----------------------------------------------------------------------------
def _queue(svc, key, n, listed):
    return [svc.post(key, _big(f"Q{i}-", listed)).json()["batch_id"] for i in range(n)]


def test_concurrent_claims_never_hand_out_the_same_batch(svc, listed_name):
    _, key = svc.tenant("claims")
    batches = set(_queue(svc, key, 4, listed_name))
    c1 = psycopg.connect(svc.url)  # transactions held open: the claimed rows stay locked
    c2 = psycopg.connect(svc.url)
    try:
        for c in (c1, c2):
            c.execute("set role service_role")
        got1 = {str(r[0]) for r in c1.execute("select batch_id from aml_claim_pending_screening(2, 60, 'w1')").fetchall()}
        got2 = {str(r[0]) for r in c2.execute("select batch_id from aml_claim_pending_screening(10, 60, 'w2')").fetchall()}
        assert len(got1) == 2 and len(got2) == 2 and not got1 & got2 and got1 | got2 == batches
        c1.commit()
        c2.commit()
        again = c1.execute("select count(*) from aml_claim_pending_screening(10, 60, 'w3')").fetchone()[0]
        assert again == 0  # every lease is still running
        c1.commit()
    finally:
        c1.close()
        c2.close()


def test_two_workers_running_together_screen_each_batch_exactly_once(svc, listed_name, monkeypatch):
    _, key = svc.tenant("race")
    batches = set(_queue(svc, key, 6, listed_name))
    real = screening.screen_targets
    calls: list[str] = []
    lock = threading.Lock()

    def counting(repo, tenant_id, batch_id, *a, **k):
        with lock:
            calls.append(batch_id)
        return real(repo, tenant_id, batch_id, *a, **k)

    monkeypatch.setattr(screening, "screen_targets", counting)
    results: list[dict] = []
    barrier = threading.Barrier(2)

    def work(label):
        barrier.wait()
        results.append(_run(svc, worker=label))

    threads = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    runs = [r for res in results for r in res["runs"]]
    assert sorted(calls) == sorted(batches)  # each batch screened by exactly one worker
    assert sorted(r["batch_id"] for r in runs) == sorted(batches)
    assert all(r["status"] == "ok" and not r["already_screened"] for r in runs)
    assert svc.one("select count(*) from batch_screenings") == 2 * len(batches)
    assert svc.one("select count(*) from batch_screening_queue where completed_at is null") == 0


def test_an_expired_lease_is_taken_over_and_the_stale_worker_cannot_double_commit(svc, listed_name):
    tenant, key = svc.tenant("lease")
    (batch,) = _queue(svc, key, 1, listed_name)
    rpc = PsycopgRepo(svc.url)
    try:
        (c1,) = rpc.call("aml_claim_pending_screening", {"p_limit": 1, "p_lease_seconds": 30, "p_worker": "dead"})
        assert str(c1["batch_id"]) == batch and c1["attempts"] == 1
        assert rpc.call("aml_claim_pending_screening", {"p_limit": 1, "p_lease_seconds": 30, "p_worker": "w2"}) == []
        svc.admin.execute("update batch_screening_queue set lease_expires_at = clock_timestamp() - interval '1 second'")
        (c2,) = rpc.call("aml_claim_pending_screening", {"p_limit": 1, "p_lease_seconds": 30, "p_worker": "w2"})
        assert str(c2["batch_id"]) == batch and c2["attempts"] == 2 and c2["lease_token"] != c1["lease_token"]
        assert svc.one("select lease_owner from batch_screening_queue") == "w2"
        # The first worker's lease is gone: it can no longer record a failure on the batch.
        assert rpc.call("aml_record_screening_failure", {"p_batch_id": batch, "p_lease_token": str(c1["lease_token"]),
                                                         "p_error": "late"}) is False
        first = screening_worker.screen_claimed(rpc, tenant, batch)  # the new owner commits
        late = screening_worker.screen_claimed(rpc, tenant, batch)  # the old worker wakes up and commits too
        assert not first["already_screened"] and late["already_screened"]
        assert late["hits"] == first["hits"] and late["list_versions"] == first["list_versions"]
        n_alerts = svc.one("select count(*) from alerts where source = 'sanctions'")
        assert n_alerts == first["alerts_created"] == first["hits"]
        assert svc.one("select count(*) from batch_screenings") == 2
        assert svc.one("select completed_at is not null and lease_token is null from batch_screening_queue")
    finally:
        rpc.close()


def test_a_failed_batch_keeps_its_lease_and_is_retried_by_a_later_run(svc, listed_name, monkeypatch):
    _, key = svc.tenant("retry")
    (batch,) = _queue(svc, key, 1, listed_name)

    def broken():
        raise RuntimeError("snapshot unavailable")

    monkeypatch.setattr(screening, "snapshot", broken)
    failed = _run(svc)
    assert failed["errors"] == 1 and failed["runs"][0]["error"] == "RuntimeError"
    assert svc.one("select last_error from batch_screening_queue") == "RuntimeError: snapshot unavailable"
    monkeypatch.undo()
    monkeypatch.setenv("AML_INLINE_SCREEN_MAX_NAMES", "2")
    assert _run(svc)["batches"] == 0  # still leased: not retried in a loop
    svc.admin.execute("update batch_screening_queue set lease_expires_at = clock_timestamp() - interval '1 second'")
    ok = _run(svc)
    assert ok["screened"] == 1 and ok["runs"][0]["attempt"] == 2 and ok["runs"][0]["batch_id"] == batch
    assert svc.one("select last_error is null and completed_at is not null from batch_screening_queue")


def test_the_worker_is_bounded_by_batch_count_and_time(svc, listed_name):
    _, key = svc.tenant("bounded")
    _queue(svc, key, 3, listed_name)
    one = _run(svc, max_batches=1)
    assert one["batches"] == 1 and one["stopped"] == "max_batches"
    ticks = iter([0.0, 0.0, 5.0, 10.0, 100.0, 100.0])
    timed = _run(svc, time_budget_s=8.0, clock=lambda: next(ticks))
    assert timed["batches"] == 1 and timed["stopped"] == "time_budget"
    rest = _run(svc)
    assert rest["batches"] == 1 and rest["stopped"] == "queue_empty"
    assert _run(svc)["batches"] == 0  # safe to run repeatedly


def test_disabled_tenants_are_not_claimed(svc, listed_name):
    tenant, key = svc.tenant("disabled")
    _queue(svc, key, 1, listed_name)
    svc.admin.execute("update tenants set disabled_at = now() where id = %s", (tenant,))
    assert _run(svc)["batches"] == 0


def test_claim_and_queue_rpcs_validate_their_input(svc, listed_name):
    tenant, key = svc.tenant("validate")
    other, _ = svc.tenant("other")
    (batch,) = _queue(svc, key, 1, listed_name)
    rpc = PsycopgRepo(svc.url)
    try:
        for args in ({"p_limit": 0, "p_lease_seconds": 60}, {"p_limit": 1, "p_lease_seconds": 5},
                     {"p_limit": 101, "p_lease_seconds": 60}):
            with pytest.raises(RepoError) as e:
                rpc.call("aml_claim_pending_screening", {**args, "p_worker": "w"})
            assert e.value.status == 422
        with pytest.raises(RepoError) as e:
            rpc.call("aml_read_screening_status", {"p_tenant_id": other, "p_batch_id": batch})
        assert e.value.status == 404
        with pytest.raises(RepoError) as e:
            rpc.call("aml_read_batch_names", {"p_tenant_id": other, "p_batch_id": batch, "p_after": None, "p_limit": 10})
        assert e.value.status == 404
        with pytest.raises(RepoError) as e:
            rpc.call("aml_defer_screening", {"p_tenant_id": other, "p_batch_id": batch, "p_distinct_names": 3})
        assert e.value.status == 404
        # Queueing again is idempotent, and a screened batch is never queued.
        again = rpc.call("aml_defer_screening", {"p_tenant_id": tenant, "p_batch_id": batch, "p_distinct_names": 99})
        assert again["status"] == "pending" and again["distinct_names"] == 4
        _run(svc)
        assert rpc.call("aml_defer_screening", {"p_tenant_id": tenant, "p_batch_id": batch, "p_distinct_names": 4}) == {"status": "done"}
        assert svc.one("select count(*) from batch_screening_queue") == 1
    finally:
        rpc.close()


# -- client read -----------------------------------------------------------------------------------
def test_clients_read_pending_then_done_and_never_another_tenants_batch(svc, listed_name):
    _, key = svc.tenant("reader")
    _, other_key = svc.tenant("stranger")
    batch = svc.post(key, _big("G", listed_name)).json()["batch_id"]
    url = f"/api/v1/batches/{batch}/screening"
    r = svc.client.get(url, headers={"X-API-Key": key})
    assert r.status_code == 200 and r.json()["sanctions"]["status"] == "pending"
    assert svc.client.get(url, headers={"X-API-Key": other_key}).status_code == 404
    assert svc.client.get(url).status_code == 401
    assert svc.client.get("/api/v1/batches/not-a-uuid/screening", headers={"X-API-Key": key}).status_code == 404
    _run(svc)
    done = svc.client.get(url, headers={"X-API-Key": key}).json()["sanctions"]
    assert done["status"] == "done" and done["hits"] >= 2 and set(done["list_versions"]) == {"OFAC_SDN", "UN"}
    inline_batch = svc.post(key, [_tx("G9", CLEAN[0])]).json()["batch_id"]
    assert svc.client.get(f"/api/v1/batches/{inline_batch}/screening",
                          headers={"X-API-Key": key}).json()["sanctions"]["status"] == "done"


def test_run_screening_script_prints_a_summary_and_exits_cleanly(svc, listed_name, monkeypatch, capsys):
    from scripts import run_screening

    _, key = svc.tenant("script")
    _queue(svc, key, 2, listed_name)
    monkeypatch.setattr(run_screening, "get_repo", lambda: PsycopgRepo(svc.url))
    assert run_screening.main(["--max-batches", "5", "--worker", "test-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["screened"] == 2 and out["worker"] == "test-run" and out["stopped"] == "queue_empty"


def test_the_hourly_workflow_screens_before_detection():
    from pathlib import Path
    wf = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "detection.yml").read_text(encoding="utf-8")
    assert "scripts/run_screening.py" in wf
    assert wf.index("scripts/run_screening.py") < wf.index("scripts/run_detection.py")
