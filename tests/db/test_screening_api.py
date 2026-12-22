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
def _bulk_alerts(as_of: str, n: int = 5001) -> list[dict]:
    evidence = {"list": "UN", "entry_id": "1", "listed_name": "X", "matched_name": "X", "screened_name": "X"}
    return [{"source": "sanctions", "dedupe_key": f"bulk:{i}", "severity": "high", "score": 1.0, "as_of": as_of,
             "evidence": evidence} for i in range(n)]


def test_a_failure_after_the_first_5000_alerts_rolls_the_whole_commit_back(svc, pg_db):
    client, admin, key = svc
    batch = _post(client, key, [_tx("RB1", "Cong ty TNHH Banh Mi Ngon")]).json()["batch_id"]
    tenant, as_of = admin.execute("select tenant_id, created_at from ingest_batches where id = %s", (batch,)).fetchone()
    admin.execute("delete from batch_screenings")
    alerts = _bulk_alerts(as_of.isoformat())
    alerts[5000]["severity"] = "nope"  # the first alert of the second slice
    with psycopg.connect(pg_db, autocommit=True) as conn:
        conn.execute("set role service_role")
        with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
            conn.execute("select aml_screen_commit(%s, %s, %s::jsonb, %s::jsonb)",
                         (tenant, batch, json.dumps(screening.list_versions(1, {})), json.dumps(alerts)))
    assert admin.execute("select count(*) from alerts").fetchone()[0] == 0
    assert admin.execute("select count(*) from batch_screenings").fetchone()[0] == 0


def test_sanctions_alerts_carry_the_batch_time_and_stay_in_their_tenant(svc, listed_name):
    from api.aml_service.repo import get_repo
    client, admin, key = svc
    repo = get_repo()
    other = str(repo.call("aml_create_tenant", {"p_name": "other", "p_base_currency": "VND"}))
    key2 = f"amlk_scr00002_{secrets.token_urlsafe(24)}"
    repo.call("aml_create_api_key", {"p_tenant_id": other, "p_prefix": "scr00002",
                                     "p_key_sha256": hashlib.sha256(key2.encode()).hexdigest(), "p_label": "t"})
    hit = _post(client, key, [_tx("SAME", listed_name)]).json()
    clean = _post(client, key2, [_tx("SAME", "Cong ty TNHH Banh Mi Ngon")]).json()
    assert hit["sanctions"]["alerts_created"] >= 1 and clean["sanctions"]["alerts_created"] == 0
    rows = admin.execute("select a.tenant_id = b.tenant_id, a.as_of = b.created_at from alerts a "
                         "join ingest_batches b on b.id = (a.evidence->>'batch_id')::uuid where a.source = 'sanctions'").fetchall()
    assert rows and set(rows) == {(True, True)}
    assert repo.call("aml_read_alerts", {"p_tenant_id": other, "p_status": None, "p_limit": 50,
                                         "p_before_created_at": None, "p_before_id": None}) == []
    # Another tenant's key cannot read the batch's screening either.
    assert client.get(f"/api/v1/batches/{hit['batch_id']}/screening", headers={"X-API-Key": key2}).status_code == 404


def test_more_than_5000_alerts_commit_in_one_transaction_and_a_screened_batch_is_kept(svc, pg_db):
    client, admin, key = svc
    body = _post(client, key, [_tx("M1", "Cong ty TNHH Banh Mi Ngon")]).json()
    batch = body["batch_id"]
    tenant = str(admin.execute("select tenant_id from ingest_batches where id = %s", (batch,)).fetchone()[0])
    admin.execute("delete from batch_screenings")
    as_of = admin.execute("select created_at from ingest_batches where id = %s", (batch,)).fetchone()[0].isoformat()
    alerts = _bulk_alerts(as_of)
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


# -- review round 2 (dot) --------------------------------------------------------------------------
def test_a_snapshot_replaced_between_reads_never_pairs_data_b_with_versions_a(monkeypatch, tmp_path):
    """The refresh swaps the live file right after the manifest is read: data and versions stay from A."""
    import shutil
    import aml_sanctions.match as match
    pq = pytest.importorskip("pyarrow.parquet")
    from aml_sanctions.config import DEFAULT_PARQUET_PATH

    live = tmp_path / "entries.parquet"
    shutil.copy(DEFAULT_PARQUET_PATH, live)
    table_a = pq.read_table(live)
    manifest_a = match.snapshot_manifest(live)
    small = table_a.slice(0, 10)
    manifest_b = {**manifest_a, "snapshot_id": "B", "total_entries": 10}
    meta = dict(small.schema.metadata or {})
    meta[b"aml_sanctions_manifest"] = json.dumps(manifest_b).encode()
    b_file = tmp_path / "b.parquet"
    pq.write_table(small.replace_schema_metadata(meta), b_file)

    real = match.snapshot_manifest
    swapped = []

    def manifest_then_swap(path):
        out = real(path)
        if not swapped:
            shutil.copyfile(b_file, live)  # the refresh lands between the two reads
            swapped.append(1)
        return out

    monkeypatch.setattr(match, "snapshot_manifest", manifest_then_swap)
    monkeypatch.setattr(screening, "_snapshot_path", lambda: live)
    screening.reset_screener()
    try:
        s, m = screening.snapshot()
        assert swapped and m["snapshot_id"] == manifest_a["snapshot_id"]
        assert s.entry_count == manifest_a["total_entries"] == table_a.num_rows
    finally:
        screening.reset_screener()


def test_an_alias_only_ofac_update_is_a_new_list_version():
    base = {"raw_file_sha256": {"sdn.csv": "a" * 64, "alt.csv": "b" * 64, "add.csv": "c" * 64, "consolidated.xml": "d" * 64}}
    alias_only = {"raw_file_sha256": {**base["raw_file_sha256"], "alt.csv": "e" * 64}}
    assert screening.list_content_sha256(base, "OFAC_SDN") != screening.list_content_sha256(alias_only, "OFAC_SDN")
    assert screening.list_content_sha256(base, "UN") == screening.list_content_sha256(alias_only, "UN") == "d" * 64
    assert len(screening.list_content_sha256(base, "OFAC_SDN")) == 64


def test_a_request_that_loses_the_screening_race_reports_the_winners_record(svc, listed_name, monkeypatch):
    client, admin, key = svc
    first = _post(client, key, [_tx("RACE1", listed_name)]).json()
    batch = first["batch_id"]
    tenant = str(admin.execute("select tenant_id from ingest_batches where id = %s", (batch,)).fetchone()[0])
    as_of = admin.execute("select created_at from ingest_batches where id = %s", (batch,)).fetchone()[0].isoformat()

    from api.aml_service.repo import get_repo
    real_repo = get_repo()
    reads = []

    class StaleFirstRead:  # this request read "not screened yet" before the winner committed
        def call(self, fn, args):
            if fn == "aml_read_batch_screening" and not reads:
                reads.append(1)
                return []
            return real_repo.call(fn, args)

    class NoHits:
        def screen(self, name):
            return []

    _, manifest = screening.snapshot()
    monkeypatch.setattr(screening, "snapshot", lambda: (NoHits(), {**manifest, "versions": {"OFAC_SDN": "X", "UN": "Y"}}))
    loser = screening.screen_batch(StaleFirstRead(), tenant, batch, [_tx("RACE1", listed_name)], {"RACE1"}, as_of)
    assert loser["already_screened"] and loser["hits"] == first["sanctions"]["hits"] >= 1
    assert loser["list_versions"] == first["sanctions"]["list_versions"]


@pytest.mark.parametrize("step", ["model_scoring", "sanctions_screening"])
def test_an_internal_4xx_after_storage_is_a_503_naming_the_batch(svc, monkeypatch, step):
    from api.aml_service import ingest
    from api.aml_service.repo import RepoError
    client, admin, key = svc

    def fail(*a, **k):
        raise RepoError(422, "[AML_VALIDATION] internal payload rejected")

    monkeypatch.setattr(ingest if step == "model_scoring" else screening,
                        "score_and_alert" if step == "model_scoring" else "screen_or_defer", fail)
    r = _post(client, key, [_tx(f"E-{step}", "Cong ty TNHH Banh Mi Ngon")])
    assert r.status_code == 503, r.text
    detail = r.json()["detail"]
    assert detail["unfinished"] == [step] and detail["batch_id"] and "replay" in detail["message"]
    assert admin.execute("select count(*) from transactions where external_id = %s", (f"E-{step}",)).fetchone()[0] == 1


# -- review round 3 (Gemini) -----------------------------------------------------------------------
def test_a_snapshot_without_embedded_manifest_must_match_manifest_json(monkeypatch, tmp_path):
    import aml_sanctions.match as match
    from aml_sanctions.config import DEFAULT_PARQUET_PATH
    import shutil

    live = tmp_path / "entries.parquet"
    shutil.copy(DEFAULT_PARQUET_PATH, live)
    stale = tmp_path / "manifest.json"
    stale.write_text(json.dumps({"parquet_sha256": "0" * 64, "versions": {}}), encoding="utf-8")
    monkeypatch.setattr(match, "snapshot_manifest", lambda path: None)
    monkeypatch.setattr(screening, "_snapshot_path", lambda: live)
    monkeypatch.setattr(screening, "MANIFEST_PATH", stale)
    screening.reset_screener()
    try:
        with pytest.raises(match.SnapshotIntegrityError):
            screening.snapshot()
    finally:
        screening.reset_screener()


def test_a_5000_distinct_name_batch_screens_within_the_request_budget():
    """Largest valid batch (MAX_BATCH_ROWS) with no repeated counterparty, through the batch path the ingest
    uses. Measured timings: data/sanctions/bench_screening.json (scripts/bench_screening.py)."""
    import random
    import time

    screening.reset_screener()
    s, _ = screening.snapshot()
    rng = random.Random(5)
    first = ["Nguyen", "Tran", "Le", "Pham", "Hoang", "Cong ty", "Smith", "Global", "Trading", "Mohammed", "Ivan", "Li"]
    mid = ["Van", "Thi", "Minh", "Logistics", "Holdings", "Petro", "Ahmad", "Wei", "Alexei", "Export", "Bank", "Group"]
    names = list(dict.fromkeys(f"{rng.choice(first)} {rng.choice(mid)} {rng.choice(mid)} {i}" for i in range(5000)))
    assert len(names) == 5000
    started = time.perf_counter()
    first_pass = screening._screen_names(s, names)
    assert time.perf_counter() - started < 90
    started = time.perf_counter()
    again = screening._screen_names(s, names)  # the same counterparties in a later batch come from the cache
    assert time.perf_counter() - started < 1
    assert again == first_pass and set(first_pass) == set(names)
    for n in names:
        assert screening._screen_cached(s, n) == first_pass[n]
    screening.reset_screener()


def test_a_snapshot_swap_never_puts_one_snapshots_results_in_anothers_cache(monkeypatch):
    """The screener and its cache are read together: results of snapshot A never land in snapshot B's cache."""
    screening.reset_screener()
    s_a, _ = screening.snapshot()

    class Other:
        def screen(self, name):
            return ()

    try:
        with screening._lock:  # a refresh replaces the snapshot after the caller picked up `s_a`
            screening._state.update(screener=Other(), cache={})
        cache_b = screening._state["cache"]
        screening._screen_cached(s_a, "Cong ty TNHH Banh Mi Ngon")
        screening._screen_names(s_a, ["Nguyen Van An"])
        assert cache_b == {}
        assert screening._cache_for(s_a) is None
    finally:
        screening.reset_screener()
