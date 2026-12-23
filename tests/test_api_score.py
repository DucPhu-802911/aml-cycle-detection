"""Tests for stateless POST /api/score, validation, rate limiting, and Docker COPY / serve-time import sanity."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re

from fastapi.testclient import TestClient
import lightgbm as lgb
import numpy as np
import pytest

from api import db as api_db, main as api_main, scorer
from pipeline.tx_features import CATEGORICAL_FEATURES, FEATURE_NAMES
from pipeline.tx_scoring import export_lgbm_model

REPO_ROOT = Path(__file__).resolve().parent.parent


def _build_tiny_model_json(dest: Path) -> Path:
    rng = np.random.default_rng(7)
    n = 300
    X = rng.normal(0.0, 1.0, size=(n, len(FEATURE_NAMES))).astype(np.float32)
    for c in CATEGORICAL_FEATURES:
        X[:, FEATURE_NAMES.index(c)] = rng.integers(0, 6, size=n).astype(np.float32)
    # Strongly reward is_ach and rev_pair_cnt_24h so round-trip history noticeably increases risk
    i_ach = FEATURE_NAMES.index("is_ach")
    i_rev = FEATURE_NAMES.index("rev_pair_cnt_24h")
    X[:, i_ach] = rng.integers(0, 2, size=n).astype(np.float32)
    X[:, i_rev] = rng.integers(0, 3, size=n).astype(np.float32)
    y = ((2.0 * X[:, i_ach] + 3.0 * X[:, i_rev] + rng.normal(0, 0.3, size=n)) > 2.5).astype(np.int32)
    dtrain = lgb.Dataset(
        X,
        label=y,
        feature_name=list(FEATURE_NAMES),
        categorical_feature=list(CATEGORICAL_FEATURES),
    )
    booster = lgb.train(
        {"objective": "binary", "num_leaves": 7, "min_data_in_leaf": 5, "verbose": -1, "seed": 7},
        dtrain,
        num_boost_round=15,
    )
    payload = export_lgbm_model(booster, FEATURE_NAMES, threshold=0.5, metadata={"version": "test-1.0"})
    dest.write_text(json.dumps(payload), encoding="utf-8")
    return dest


@pytest.fixture()
def score_client(tmp_path: Path, monkeypatch):
    # Minimal data dir with tiny model + empty pipeline_meta.json
    _build_tiny_model_json(tmp_path / "aml_lgbm_model.json")
    (tmp_path / "pipeline_meta.json").write_text(
        json.dumps({"dataset": "test", "raw_rows": 0, "clean_rows": 0, "clean_laundering": 0, "params": {}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(api_db, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(scorer.rate_limiter, "max_requests", 100)
    scorer.rate_limiter.reset()
    with TestClient(api_main.app) as client:
        yield client, tmp_path
    scorer.rate_limiter.reset()


def _sample_tx(ts="2022-09-09 10:00", fb="010", fa="A1", tb="020", ta="B1", amt=5000.0, fmt="ACH"):
    return {
        "timestamp": ts,
        "from_bank": fb,
        "from_account": fa,
        "to_bank": tb,
        "to_account": ta,
        "amount_paid": amt,
        "payment_currency": "US Dollar",
        "payment_format": fmt,
    }


def test_score_json_array_and_stateless_headers(score_client):
    client, tmp_path = score_client
    before_files = sorted(p.name for p in tmp_path.iterdir())
    payload = [
        _sample_tx("2022-09-09 09:00", "010", "A1", "020", "B1", 9000.0, "ACH"),
        _sample_tx("2022-09-09 09:30", "020", "B1", "010", "A1", 8900.0, "ACH"),
        _sample_tx("2022-09-09 10:00", "030", "C1", "040", "D1", 50.0, "Credit Card"),
    ]
    resp = client.post("/api/score", json=payload)
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("cache-control") == "no-store"

    data = resp.json()
    assert data["summary"]["scored_rows"] == 3
    assert data["summary"]["history_rows"] == 0
    assert len(data["results"]) == 3
    # Ranked descending by risk_probability
    probs = [r["risk_probability"] for r in data["results"]]
    assert probs == sorted(probs, reverse=True)
    # Every scored row includes plain-language reasons
    for row in data["results"]:
        assert 0.0 <= row["risk_score"] <= 100.0
        assert row["risk_band"] in ("High", "Medium", "Low")
        assert len(row["reasons"]) >= 1
        assert all({"code", "label", "detail", "impact"} == set(x.keys()) for x in row["reasons"])

    # Stateless: no files written to DATA_DIR
    after_files = sorted(p.name for p in tmp_path.iterdir())
    assert after_files == before_files


def test_score_json_with_optional_history_affects_past_features_only(score_client):
    client, _ = score_client
    target = [_sample_tx("2022-09-09 10:00", "020", "B1", "010", "A1", 8900.0, "ACH")]
    r_no_hist = client.post("/api/score", json={"transactions": target, "history": []})
    assert r_no_hist.status_code == 200

    # Add past reverse transfer A1 -> B1 in history (creates 2-hop round-trip signal at 10:00)
    hist = [_sample_tx("2022-09-09 09:00", "010", "A1", "020", "B1", 9000.0, "ACH")]
    r_with_hist = client.post("/api/score", json={"transactions": target, "history": hist})
    assert r_with_hist.status_code == 200

    d_no = r_no_hist.json()
    d_hi = r_with_hist.json()
    assert d_hi["summary"]["scored_rows"] == 1
    assert d_hi["summary"]["history_rows"] == 1
    assert len(d_hi["results"]) == 1
    assert d_hi["results"][0]["risk_probability"] > d_no["results"][0]["risk_probability"]


def test_score_csv_raw_and_ibm_duplicate_account_header_and_multipart(score_client):
    client, _ = score_client
    # 1. Raw text/csv using IBM AML's exact duplicate "Account" header
    ibm_csv = (
        "Timestamp,From Bank,Account,To Bank,Account,Amount Received,Receiving Currency,"
        "Amount Paid,Payment Currency,Payment Format,Is Laundering\n"
        "2022/09/09 08:00,010,8000A,020,8000B,5000.00,US Dollar,5000.00,US Dollar,ACH,0\n"
        "2022/09/09 08:30,020,8000B,010,8000A,4900.00,US Dollar,4900.00,US Dollar,ACH,0\n"
    )
    r1 = client.post("/api/score", content=ibm_csv.encode("utf-8"), headers={"Content-Type": "text/csv"})
    assert r1.status_code == 200, r1.text
    assert r1.json()["summary"]["scored_rows"] == 2
    assert {row["from_account"] for row in r1.json()["results"]} == {"10_8000A", "20_8000B"}

    # 2. Template CSV download -> re-upload via multipart/form-data
    tpl = client.get("/api/score/template.csv")
    assert tpl.status_code == 200
    r2 = client.post(
        "/api/score",
        files={"file": ("template.csv", tpl.content, "text/csv")},
    )
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["summary"]["history_rows"] == 18
    assert body["summary"]["scored_rows"] == 5


def test_score_strict_validation_returns_per_row_errors(score_client):
    client, _ = score_client
    bad_rows = [
        _sample_tx("not-a-date", "010", "A1", "020", "B1", 100.0, "ACH"),
        _sample_tx("2022-09-09 10:00", "", "A1", "020", "B1", -50.0, "ACH"),
        _sample_tx("2022-09-09 10:00", "010", "A1", "020", "B1", "NaN", ""),
    ]
    resp = client.post("/api/score", json=bad_rows)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["total_errors"] >= 5
    errs = detail["errors"]
    err_pairs = {(e["row"], e["field"]) for e in errs}
    assert (1, "timestamp") in err_pairs
    assert (2, "from_bank") in err_pairs
    assert (2, "amount_paid") in err_pairs
    assert (3, "amount_paid") in err_pairs
    assert (3, "payment_format") in err_pairs


def test_score_csv_says_which_columns_are_missing(score_client):
    client, _ = score_client
    body = "timestamp,from_bank,from_account,amount_paid\n2022-09-09 10:00,010,A1,5\n2022-09-09 11:00,010,A1,6\n"
    resp = client.post("/api/score", content=body, headers={"Content-Type": "text/csv"})
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    missing = ["to_bank", "to_account", "payment_currency", "payment_format"]
    assert detail["message"] == f"The CSV header lacks 4 required column(s): {', '.join(missing)}."
    assert [(e["row"], e["field"], e["message"]) for e in detail["errors"]] == [(0, f, "column missing") for f in missing]


def test_score_enforces_5mb_and_20k_row_limits(score_client):
    client, _ = score_client
    # 1. > 5 MB payload -> 413
    oversized = b" " * (scorer.MAX_UPLOAD_BYTES + 1024)
    r_big = client.post("/api/score", content=oversized, headers={"Content-Type": "application/json"})
    assert r_big.status_code == 413

    # 2. > 20,000 rows in compact CSV (< 5 MB) -> 413
    header = "timestamp,from_bank,from_account,to_bank,to_account,amount_paid,payment_currency,payment_format\n"
    line = "2022-09-09 10:00,1,A,2,B,10,US Dollar,ACH\n"
    csv_20001 = (header + line * 20_001).encode("utf-8")
    assert len(csv_20001) < scorer.MAX_UPLOAD_BYTES
    r_rows = client.post("/api/score", content=csv_20001, headers={"Content-Type": "text/csv"})
    assert r_rows.status_code == 413


def test_score_rate_limit_and_cors_post(score_client, monkeypatch):
    client, _ = score_client
    # CORS preflight allows POST
    pre = client.options(
        "/api/score",
        headers={"Origin": "https://example.com", "Access-Control-Request-Method": "POST"},
    )
    assert pre.status_code in (200, 204)
    assert "POST" in (pre.headers.get("access-control-allow-methods") or "")

    # Rate limit triggers 429 with Retry-After
    monkeypatch.setattr(scorer.rate_limiter, "max_requests", 2)
    scorer.rate_limiter.reset()
    row = [_sample_tx()]
    assert client.post("/api/score", json=row).status_code == 200
    assert client.post("/api/score", json=row).status_code == 200
    r3 = client.post("/api/score", json=row)
    assert r3.status_code == 429
    assert int(r3.headers["retry-after"]) >= 1


def test_docker_copy_list_and_lightweight_serve_imports():
    """Sanity check: Dockerfile copies every local package imported by api.* and serve-time avoids heavy ML libs."""
    dockerfile_text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    copied_sources = set()
    for line in dockerfile_text.splitlines():
        m = re.match(r"^\s*COPY\s+([^\s]+)\s+([^\s]+)", line)
        if m:
            copied_sources.add(m.group(1).rstrip("/"))

    # Recursively trace local imports starting from all api/*.py modules
    local_roots = {"api", "pipeline", "scripts"}
    visited_files: set[Path] = set()
    queue: list[Path] = sorted((REPO_ROOT / "api").glob("*.py"))
    imported_top_pkgs: set[str] = set()
    imported_local_roots: set[str] = set()

    while queue:
        fpath = queue.pop()
        if fpath in visited_files or not fpath.exists():
            continue
        visited_files.add(fpath)
        tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
        for node in ast.walk(tree):
            mod = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    imported_top_pkgs.add(top)
                    if top in local_roots:
                        imported_local_roots.add(top)
                        cand = REPO_ROOT / Path(*alias.name.split(".")).with_suffix(".py")
                        if cand.exists():
                            queue.append(cand)
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.level == 0:
                    mod = node.module
                    top = mod.split(".")[0]
                    imported_top_pkgs.add(top)
                    if top in local_roots:
                        imported_local_roots.add(top)
                        cand = REPO_ROOT / Path(*mod.split(".")).with_suffix(".py")
                        if cand.exists():
                            queue.append(cand)
                        init_cand = REPO_ROOT / Path(*mod.split(".")) / "__init__.py"
                        if init_cand.exists():
                            queue.append(init_cand)

    # Every imported local package (api, pipeline) must be in Dockerfile COPY
    for pkg in imported_local_roots:
        assert pkg in copied_sources, f"Dockerfile missing COPY for local package imported at serve time: {pkg}"
    assert "data/processed" in copied_sources, "Dockerfile must COPY data/processed"

    # Serve-time code must NEVER import heavy offline/training dependencies
    forbidden_at_serve = {"pyspark", "pandas", "polars", "lightgbm", "scipy", "sklearn", "pyarrow"}
    leaked = imported_top_pkgs & forbidden_at_serve
    assert not leaked, f"Serve-time api/* transitively imports forbidden heavy packages: {sorted(leaked)}"


def test_real_model_artifact_size_and_live_scoring_endpoint(monkeypatch):
    """End-to-end check on real data/processed/aml_lgbm_model.json (< 5 MB) and /api/model/eval."""
    real_dir = REPO_ROOT / "data" / "processed"
    model_file = real_dir / "aml_lgbm_model.json"
    eval_file = real_dir / "model_eval.json"
    assert model_file.exists(), "Missing trained model artifact data/processed/aml_lgbm_model.json"
    assert model_file.stat().st_size < 5_000_000, f"Model artifact exceeds 5 MB: {model_file.stat().st_size}"
    assert eval_file.exists(), "Missing data/processed/model_eval.json"

    monkeypatch.setattr(api_db, "DATA_DIR", str(real_dir))
    scorer.rate_limiter.reset()
    with TestClient(api_main.app) as client:
        ev = client.get("/api/model/eval")
        assert ev.status_code == 200
        ev_data = ev.json()
        assert ev_data["hi_small"]["test_headline"]["pr_auc"] > 0.3
        assert ev_data["li_small_out_of_sample"]["active_days_1_10"]["rows"] > 6_000_000

        tpl = client.get("/api/score/template.csv")
        assert tpl.status_code == 200
        resp = client.post("/api/score", files={"file": ("tpl.csv", tpl.content, "text/csv")})
        assert resp.status_code == 200, resp.text
        scored = resp.json()
        assert scored["summary"]["scored_rows"] == 5
        assert scored["summary"]["history_rows"] == 18
        # The sample shows what an alert looks like: the pass-through row, and only that one.
        assert scored["summary"]["flagged_alerts"] == 1
        assert scored["results"][0]["tx_id"] == "TX-1005"
        # "Try sample CSV" on the web page sends its own copy of the template.
        page = (REPO_ROOT / "web/src/features/score/index.tsx").read_text(encoding="utf-8")
        block = page.split("const TEMPLATE_CSV = [", 1)[1].split("].join", 1)[0]
        assert re.findall(r"^  '(.*)',\r?$", block, re.M) == tpl.text.splitlines()
        assert all(len(r["reasons"]) >= 1 for r in scored["results"])


def test_score_aware_timestamps_convert_to_utc_before_dropping_tzinfo(score_client):
    """Bug 1: 10:00+02:00 (= 08:00 UTC) must sort before 09:00Z and must not get the later event's ROUND_TRIP."""
    client, _ = score_client
    t_early = scorer._parse_timestamp("2022-09-09T10:00:00+02:00")
    t_late = scorer._parse_timestamp("2022-09-09T09:00:00Z")
    assert t_early is not None and t_late is not None
    assert t_early < t_late, f"Expected 10:00+02:00 (08:00Z) < 09:00Z, got {t_early} vs {t_late}"

    tx_early = {**_sample_tx("2022-09-09T10:00:00+02:00", "010", "A1", "020", "B1", 9000.0, "ACH"), "tx_id": "EARLY"}
    tx_late = {**_sample_tx("2022-09-09T09:00:00Z", "020", "B1", "010", "A1", 8900.0, "ACH"), "tx_id": "LATE"}

    r_alone = client.post("/api/score", json=[tx_early])
    assert r_alone.status_code == 200, r_alone.text
    p_early_alone = r_alone.json()["results"][0]["risk_probability"]

    r_both = client.post("/api/score", json=[tx_early, tx_late])
    assert r_both.status_code == 200, r_both.text
    by_id = {r["tx_id"]: r for r in r_both.json()["results"]}

    assert by_id["EARLY"]["timestamp"] == "2022-09-09 08:00"
    assert by_id["LATE"]["timestamp"] == "2022-09-09 09:00"
    assert by_id["EARLY"]["timestamp"] < by_id["LATE"]["timestamp"]
    # Early event must not leak the later reverse transfer as ROUND_TRIP
    assert "ROUND_TRIP" not in [x["code"] for x in by_id["EARLY"]["reasons"]]
    assert by_id["EARLY"]["risk_probability"] == p_early_alone


def _limited(client, monkeypatch, headers: list[dict]) -> list[int]:
    monkeypatch.setattr(scorer.rate_limiter, "max_requests", 2)
    scorer.rate_limiter.reset()
    return [client.post("/api/score", json=[_sample_tx()], headers=h).status_code for h in headers]


def test_rate_limit_on_render_follows_cloudflares_client_address(score_client, monkeypatch):
    client, _ = score_client
    monkeypatch.setenv("RENDER", "true")
    # One visitor: Render's last X-Forwarded-For hop rotates and the first one is whatever the caller sends.
    one = [{"CF-Connecting-IP": "203.0.113.5", "X-Forwarded-For": f"10.0.0.{i}, 203.0.113.5, 172.71.0.{i}"} for i in range(3)]
    assert _limited(client, monkeypatch, one) == [200, 200, 429]
    # Different visitors behind the same proxy hop do not share a bucket.
    many = [{"CF-Connecting-IP": f"203.0.113.{i}", "X-Forwarded-For": "172.71.0.9"} for i in range(4)]
    assert _limited(client, monkeypatch, many) == [200] * 4
    # Rotating inside one IPv6 /64, or sending no usable address, does not give a new bucket.
    assert _limited(client, monkeypatch, [{"CF-Connecting-IP": f"2001:db8:1:2::{i}"} for i in range(1, 4)]) == [200, 200, 429]
    assert _limited(client, monkeypatch, [{"X-Forwarded-For": f"10.0.0.{i}"} for i in range(3)]) == [200, 200, 429]


def test_rate_limit_elsewhere_trusts_no_header(score_client, monkeypatch):
    client, _ = score_client
    monkeypatch.delenv("RENDER", raising=False)
    spoofed = [{"CF-Connecting-IP": f"203.0.113.{i}", "X-Forwarded-For": f"10.0.0.{i}"} for i in range(3)]
    assert _limited(client, monkeypatch, spoofed) == [200, 200, 429]


def test_score_multipart_chunked_8mb_returns_413_and_closes_form(score_client, monkeypatch):
    """Bug 3: chunked 8 MB multipart body (no Content-Length) must return 413 before form(), and form.close() must run."""
    import asyncio
    from starlette.datastructures import FormData

    client, _ = score_client
    boundary = b"----amlchunkedboundary"
    small_csv = (
        b"timestamp,from_bank,from_account,to_bank,to_account,amount_paid,payment_currency,payment_format\n"
        b"2022-09-09 10:00,010,A1,020,B1,100.0,US Dollar,ACH\n"
    )
    # 8 MB chunked multipart payload (no Content-Length header) with small valid file + 8 MB extra part
    head = (
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="file"; filename="ok.csv"\r\n'
        b"Content-Type: text/csv\r\n\r\n"
        + small_csv + b"\r\n"
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="extra"; filename="big.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n"
    )
    tail = b"\r\n--" + boundary + b"--\r\n"
    chunk = b"X" * 65_536
    n_chunks = 128  # 8 MB

    def body_gen():
        yield head
        for _ in range(n_chunks):
            yield chunk
        yield tail

    r_big = client.post(
        "/api/score",
        content=body_gen(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"},
    )
    assert r_big.status_code == 413

    # True streaming ASGI check (no Content-Length): server must stop reading at MAX_UPLOAD_BYTES + 64 KiB
    chunks = [head] + [chunk] * n_chunks + [tail]
    idx = 0
    bytes_received = 0
    status_code = None

    async def receive():
        nonlocal idx, bytes_received
        if idx < len(chunks):
            data = chunks[idx]
            idx += 1
            bytes_received += len(data)
            return {"type": "http.request", "body": data, "more_body": idx < len(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = msg["status"]

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/score",
        "raw_path": b"/api/score",
        "query_string": b"",
        "headers": [(b"content-type", f"multipart/form-data; boundary={boundary.decode()}".encode())],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    asyncio.run(api_main.app(scope, receive, send))
    assert status_code == 413
    assert bytes_received < 6 * 1024 * 1024, f"ASGI stream was not aborted early: read {bytes_received} bytes"

    # Also verify form.close() is awaited in finally on valid and error multipart requests
    close_calls = 0
    orig_close = FormData.close

    async def tracked_close(self):
        nonlocal close_calls
        close_calls += 1
        return await orig_close(self)

    monkeypatch.setattr(FormData, "close", tracked_close)
    r_ok = client.post("/api/score", files={"file": ("ok.csv", small_csv, "text/csv")})
    assert r_ok.status_code == 200
    assert close_calls == 1

    r_missing = client.post("/api/score", files={"wrong_field": ("ok.csv", small_csv, "text/csv")})
    assert r_missing.status_code == 422
    assert close_calls == 2


def test_score_rejects_huge_amount_with_422_not_500(score_client):
    """Bug 4: amounts > 1e15 (including 1.797e308) must return 422, not 500."""
    client, _ = score_client
    resp = client.post("/api/score", json=[_sample_tx(amt=1.797e308)])
    assert resp.status_code == 422
    fields = {e["field"] for e in resp.json()["detail"]["errors"]}
    assert "amount_paid" in fields

    resp_over = client.post("/api/score", json=[_sample_tx(amt=1e16)])
    assert resp_over.status_code == 422


def test_score_csv_200kb_single_field_returns_422(score_client):
    """Bug 5: csv.Error (e.g. 200 KB single field exceeding csv.field_size_limit) must return 422."""
    client, _ = score_client
    big_field = "A" * 204_800
    csv_payload = (
        "timestamp,from_bank,from_account,to_bank,to_account,amount_paid,payment_currency,payment_format\n"
        f"2022-09-09 10:00,010,{big_field},020,B1,100.0,US Dollar,ACH\n"
    ).encode("utf-8")
    resp = client.post("/api/score", content=csv_payload, headers={"Content-Type": "text/csv"})
    assert resp.status_code == 422


def test_score_rejects_unknown_currency_with_422_listing_supported_codes(score_client):
    """Unknown payment_currency or receiving_currency (including in history/CSV) must return 422 listing supported codes."""
    from pipeline.config import SUPPORTED_CURRENCIES

    client, _ = score_client

    # 1. Unknown payment_currency in JSON
    tx_bad_pay = {**_sample_tx(), "payment_currency": "UNKNOWN_COIN"}
    resp = client.post("/api/score", json=[tx_bad_pay])
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    errs = detail["errors"]
    assert any(e["row"] == 1 and e["section"] == "transactions" and e["field"] == "payment_currency" for e in errs)
    msg = next(e["message"] for e in errs if e["field"] == "payment_currency")
    assert "UNKNOWN_COIN" in msg
    for code in SUPPORTED_CURRENCIES:
        assert code in msg, f"422 message missing supported currency {code!r}: {msg}"

    # 2. Unknown receiving_currency in JSON
    tx_bad_recv = {**_sample_tx(), "receiving_currency": "MARS_BUCK"}
    resp_recv = client.post("/api/score", json=[tx_bad_recv])
    assert resp_recv.status_code == 422
    errs_recv = resp_recv.json()["detail"]["errors"]
    assert any(e["field"] == "receiving_currency" for e in errs_recv)
    msg_recv = next(e["message"] for e in errs_recv if e["field"] == "receiving_currency")
    assert "MARS_BUCK" in msg_recv
    assert "VND" in msg_recv and "US Dollar" in msg_recv

    # 3. Unknown currency in history row
    resp_hist = client.post(
        "/api/score",
        json={"transactions": [_sample_tx()], "history": [{**_sample_tx(), "payment_currency": "FAKE_CUR"}]},
    )
    assert resp_hist.status_code == 422
    errs_hist = resp_hist.json()["detail"]["errors"]
    assert any(e["section"] == "history" and e["field"] == "payment_currency" for e in errs_hist)

    # 4. Unknown currency in CSV upload
    bad_csv = (
        "timestamp,from_bank,from_account,to_bank,to_account,amount_paid,payment_currency,payment_format\n"
        "2022-09-09 10:00,010,A1,020,B1,1000000,FAKE_VND,ACH\n"
    ).encode("utf-8")
    resp_csv = client.post("/api/score", content=bad_csv, headers={"Content-Type": "text/csv"})
    assert resp_csv.status_code == 422
    assert "VND" in json.dumps(resp_csv.json())


def test_score_accepts_vnd_and_converts_using_shared_fx_rate(monkeypatch):
    """POST /api/score must accept VND and convert 1,000,000 VND identically to training-feature code."""
    from datetime import datetime
    from pipeline.config import FX_TO_USD, convert_to_usd
    from pipeline.tx_features import compute_features_from_rows
    from pipeline.tx_scoring import LightGBMNumpyModel

    real_dir = REPO_ROOT / "data" / "processed"
    monkeypatch.setattr(api_db, "DATA_DIR", str(real_dir))
    scorer.rate_limiter.reset()

    with TestClient(api_main.app) as client:
        vnd_tx = {
            **_sample_tx("2022-09-09 10:00", "010", "VN1", "020", "VN2", 1_000_000.0, "ACH"),
            "payment_currency": "VND",
            "receiving_currency": "VND",
            "amount_received": 1_000_000.0,
        }
        r_vnd = client.post("/api/score", json=[vnd_tx])
        assert r_vnd.status_code == 200, r_vnd.text
        res_vnd = r_vnd.json()["results"][0]
        assert res_vnd["payment_currency"] == "VND"
        assert res_vnd["receiving_currency"] == "VND"

        # Single source of truth: API prediction matches direct training-feature pipeline + model
        model = LightGBMNumpyModel.load(real_dir / "aml_lgbm_model.json")
        _, X_direct = compute_features_from_rows([
            (1, datetime(2022, 9, 9, 10, 0), "010", "VN1", "020", "VN2", 1_000_000.0, "VND", 1_000_000.0, "VND", "ACH")
        ])
        direct_prob = round(float(model.predict_proba(X_direct)[0]), 6)
        assert res_vnd["risk_probability"] == direct_prob

        # 1,000,000 VND must convert to ~$38.52 USD, never $1,000,000 USD
        assert "VND" in FX_TO_USD
        expected_usd = convert_to_usd(1_000_000.0, "VND")
        assert 10.0 < expected_usd < 100.0
        for reason in res_vnd["reasons"]:
            assert "$1,000,000" not in reason["detail"]

        # Existing template CSV fixture predictions remain bit-identical to pre-fix baseline
        tpl = client.get("/api/score/template.csv")
        assert tpl.status_code == 200
        r_tpl = client.post("/api/score", files={"file": ("tpl.csv", tpl.content, "text/csv")})
        assert r_tpl.status_code == 200
        by_id = {r["tx_id"]: r["risk_probability"] for r in r_tpl.json()["results"]}
        assert by_id == {
            "TX-1005": 0.354064,
            "TX-1002": 0.051472,
            "TX-1001": 0.009911,
            "TX-1003": 0.008091,
            "TX-1004": 9e-06,
        }


_ROW = ('{"timestamp":"%s","from_bank":"010","from_account":"%s","to_bank":"020","to_account":"B1","tx_id":"%s",'
        '"amount_paid":%s,"payment_currency":"US Dollar","payment_format":"%s"}')


@pytest.mark.parametrize("body, status", [
    ("[" * 100_000, 400),
    ("[" + _ROW % ("2022-09-09 10:00", "A1", "T", "1" + "0" * 5000, "ACH") + "]", 400),  # over Python's int digit limit
    ("[" + _ROW % ("2022-09-09 10:00", "A1", "T", "1" + "0" * 400, "ACH") + "]", 422),  # an int beyond any double
    ("[" + _ROW % ("2022-09-09 10:00", "A1", "T", "1" + "0" * 39, "ACH") + "]", 422),  # beyond INT128
    ("[" + _ROW % ("2022-09-09 10:00", "\\ud800", "T", "5", "ACH") + "]", 422),
    ("[" + _ROW % ("2022-09-09 10:00", "A1", "\\ud800", "5", "ACH") + "]", 422),
    ("[" + _ROW % ("0001-01-01T00:00:00+10:00", "A1", "T", "5", "ACH") + "]", 422),
    ("[" + _ROW % ("2022-09-09 10:00", "A1", "T", "5", "Banana") + "]", 422),
])
def test_bad_input_is_a_client_error_never_a_500(score_client, body, status):
    client, _ = score_client
    r = client.post("/api/score", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == status and r.json()["detail"]


def test_payment_format_is_case_insensitive(score_client):
    client, _ = score_client
    a, b = (client.post("/api/score", json=[_sample_tx(fmt=f)]).json()["results"][0] for f in ("ACH", "ach"))
    assert a == b and b["payment_format"] == "ACH"
