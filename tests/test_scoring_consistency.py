"""Tests for A4:
1. Single source of truth for risk scores across API screens with clearly labeled PIT vs Batch fields.
2. Exact parity between pipeline/marts.py and dbt mart_cycles on the same fixture.
3. Singular dbt test genuinely catches PIT leakage (not tautological).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import duckdb
import pandas as pd
import pytest

from api import db as api_db, service
from pipeline import marts
from tests.test_pit_scoring import _write_pit_fixture

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_full_fixture(tmp_path: Path) -> Path:
    data_dir = _write_pit_fixture(tmp_path)
    # Minimal extra tables so api.db.init() and all dbt models can load cleanly
    ce = pd.read_parquet(data_dir / "cycle_edges.parquet")
    ce.drop(columns=["cycle_key", "hops", "step", "gap_h"]).to_parquet(
        data_dir / "account_transactions.parquet", index=False
    )
    pd.DataFrame({"rank": [1, 2], "tx_id": [1001, 1002], "label": [0, 0]}).to_parquet(
        data_dir / "baseline_rank.parquet", index=False
    )
    pd.DataFrame({"day": ["2022-09-05"], "transactions": [100], "laundering": [1]}).to_parquet(
        data_dir / "daily.parquet", index=False
    )
    pd.DataFrame({"payment_format": ["Cheque"], "transactions": [100], "laundering": [1]}).to_parquet(
        data_dir / "payment_formats.parquet", index=False
    )
    pd.DataFrame({
        "alert_id": ["FO-00001"],
        "typology": ["FAN_OUT"],
        "account": ["1_A"],
        "day": ["2022-09-05"],
        "in_peers": [0],
        "out_peers": [5],
        "tx_count": [5],
        "amount_usd": [5000.0],
        "start_ts": ["2022-09-05 08:00"],
        "end_ts": ["2022-09-05 09:00"],
        "laundering_tx": [0],
        "is_laundering": [False],
        "precision_tx": [0.0],
    }).to_parquet(data_dir / "typology_alerts.parquet", index=False)
    pd.DataFrame({
        "typology": ["ROUND_TRIP"],
        "name": ["Round-trip"],
        "rule": ["rule"],
        "alerts": [1],
        "flagged_tx": [2],
        "true_pos": [0],
        "precision": [0.0],
        "recall": [0.0],
        "lift": [0.0],
        "amount_usd_flagged": [1000.0],
        "amount_usd_laundering": [0.0],
        "baseline_precision": [0.0],
        "vs_baseline": [None],
    }).to_parquet(data_dir / "typology_summary.parquet", index=False)
    (data_dir / "pipeline_meta.json").write_text(
        json.dumps({
            "generated_at": "2026-01-01 00:00:00",
            "dataset": "synthetic-fixture",
            "params": {
                "window_hours": 24,
                "max_window_hours": 72,
                "hub_threshold": 1000,
                "hops": [2, 3],
                "dev_day": "2022-09-01",
                "fan_out_min_peers": 5,
                "pass_through_min_in": 3,
                "pass_through_min_out": 2,
            },
            "raw_rows": 100,
            "clean_rows": 100,
            "clean_laundering": 1,
            "accounts_in_clean_data": 20,
            "time_range": ["2022-08-31 12:00:00", "2022-09-08 06:00:00"],
            "funnel": [],
            "checks": {},
            "orphan_accounts": 0,
            "hubs": [],
            "cycle_search": {"paths2": 10, "cycles2": 12, "cycles3": 1},
            "typology_counts": {},
            "runtime": {"spark": "test", "cores": 1, "driver_memory": "1g", "shuffle_partitions": 2, "os": "test", "timings_s": {}, "total_s": 0.1},
        }),
        encoding="utf-8",
    )
    return data_dir


def test_api_screens_agree_on_pit_and_label_batch_clearly(tmp_path: Path, monkeypatch):
    """Alerts, Cycles explorer, Cycle detail, and Account screens must agree on PIT primary score
    and label PIT vs Batch fields clearly."""
    data_dir = _write_full_fixture(tmp_path)
    con = marts.build(str(data_dir), window_hours=24)
    con.close()

    monkeypatch.setattr(api_db, "DATA_DIR", str(data_dir))
    api_db.init()

    # Account 1_B4 ONLY participates in C_FAST_EARLY_CLOSE (PIT=10, Batch=55)!
    # So its max_risk on account lookup & account detail MUST equal C_FAST_EARLY_CLOSE's PIT score (10),
    # NOT its Batch score (55).
    alerts = service.alert_queue(24, 300)
    cycles_page = service.list_cycles({"window": 24}, 1, 50, "risk_score_pit", "desc")
    acc_detail = service.account_detail("1_B4", 24)
    acc_search = service.search_accounts("1_B4")

    assert acc_detail is not None and len(acc_detail["cycles"]) == 1
    cid = acc_detail["cycles"][0]["cycle_id"]

    alert_row = next(r for r in alerts["rows"] if r["cycle_id"] == cid)
    explorer_row = next(r for r in cycles_page["rows"] if r["cycle_id"] == cid)
    detail_row = service.cycle_detail(cid)["cycle"]
    acc_cycle_row = acc_detail["cycles"][0]

    # Clearly labeled PIT and Batch fields everywhere
    for name, row in [
        ("alert_queue", alert_row),
        ("list_cycles", explorer_row),
        ("cycle_detail", detail_row),
        ("account_detail.cycles", acc_cycle_row),
    ]:
        assert "risk_score_pit" in row, f"{name} missing risk_score_pit"
        assert "risk_score_batch" in row, f"{name} missing risk_score_batch"
        assert row["risk_score_pit"] == 10, f"{name} PIT mismatch: {row['risk_score_pit']}"
        assert row["risk_score_batch"] == 55, f"{name} Batch mismatch: {row['risk_score_batch']}"

    # Account summary & search must report PIT as primary max_risk (10), not Batch (55), and also expose batch
    assert acc_detail["summary"]["max_risk_pit"] == 10
    assert acc_detail["summary"]["max_risk_batch"] == 55
    assert acc_detail["summary"]["max_risk"] == 10
    assert len(acc_search) == 1
    assert acc_search[0]["max_risk_pit"] == 10
    assert acc_search[0]["max_risk_batch"] == 55
    assert acc_search[0]["max_risk"] == 10

    # min_score filter in cycle explorer must filter on PIT score by default (so min_score=45 excludes C_FAST_EARLY_CLOSE)
    filtered = service.list_cycles({"window": 24, "min_score": 45}, 1, 50, "risk_score_pit", "desc")
    assert cid not in {r["cycle_id"] for r in filtered["rows"]}


def test_marts_py_and_dbt_mart_cycles_produce_identical_results(tmp_path: Path):
    """A4 parity test: pipeline/marts.py and dbt mart_cycles must produce identical tables on a fixture."""
    data_dir = _write_full_fixture(tmp_path)

    # 1. Run pipeline/marts.py
    con_py = marts.build(str(data_dir), window_hours=24)
    py_df = con_py.execute("SELECT * FROM cycles ORDER BY cycle_id").df()
    con_py.close()

    # 2. Run dbt build against the exact same fixture directory
    dbt_exe = Path(sys.executable).parent / ("dbt.exe" if os.name == "nt" else "dbt")
    if not dbt_exe.exists():
        pytest.skip("dbt CLI not installed in this Python environment")

    profile_dir = tmp_path / "dbt_profile"
    profile_dir.mkdir()
    db_file = (tmp_path / "dbt_parity.duckdb").as_posix()
    (profile_dir / "profiles.yml").write_text(
        f"aml_duckdb:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: '{db_file}'\n      threads: 2\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["DBT_DATA_DIR"] = data_dir.as_posix()
    res = subprocess.run(
        [
            str(dbt_exe),
            "build",
            "--profiles-dir",
            str(profile_dir),
            "--target-path",
            str(tmp_path / "dbt_target"),
            "--log-path",
            str(tmp_path / "dbt_logs"),
        ],
        cwd=str(REPO_ROOT / "dbt"),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"dbt build failed:\n{res.stdout}\n{res.stderr}"

    con_dbt = duckdb.connect(db_file, read_only=True)
    dbt_df = con_dbt.execute("SELECT * FROM mart_cycles ORDER BY cycle_id").df()
    con_dbt.close()

    # Exact column set and row-by-row equality (ignoring only column ordering if any)
    assert set(py_df.columns) == set(dbt_df.columns), (
        f"Column mismatch: py_only={set(py_df.columns) - set(dbt_df.columns)}, "
        f"dbt_only={set(dbt_df.columns) - set(py_df.columns)}"
    )
    dbt_df = dbt_df[py_df.columns]
    pd.testing.assert_frame_equal(py_df.reset_index(drop=True), dbt_df.reset_index(drop=True), check_dtype=False)


def test_singular_dbt_test_replaces_tautology_and_catches_start_ts_bug(tmp_path: Path):
    """The tautological assert_pit_never_exceeds_batch.sql must be replaced with a real test
    that fails on start_ts leakage and passes on end_ts PIT scoring."""
    tautology = REPO_ROOT / "dbt" / "tests" / "assert_pit_never_exceeds_batch.sql"
    assert not tautology.exists(), "Tautological test assert_pit_never_exceeds_batch.sql must be replaced"

    singular_tests = list((REPO_ROOT / "dbt" / "tests").glob("*.sql"))
    assert len(singular_tests) >= 1, "At least one real singular dbt test must exist"

    # Build fixture and verify the singular test SQL catches injected start_ts leakage
    data_dir = _write_full_fixture(tmp_path)
    con = marts.build(str(data_dir), window_hours=24)
    con.execute(
        f"CREATE VIEW stg_cycle_edges AS SELECT *, CAST(ts AS TIMESTAMP) AS ts_cast "
        f"FROM read_parquet('{(data_dir / 'cycle_edges.parquet').as_posix()}')"
    )
    # Create clean stg_cycle_edges with TIMESTAMP ts
    con.execute(
        f"CREATE OR REPLACE VIEW stg_cycle_edges AS "
        f"SELECT * REPLACE (CAST(ts AS TIMESTAMP) AS ts) "
        f"FROM read_parquet('{(data_dir / 'cycle_edges.parquet').as_posix()}')"
    )
    con.execute("CREATE TABLE mart_cycles AS SELECT * FROM cycles")

    test_sql = singular_tests[0].read_text(encoding="utf-8")
    rendered = (
        test_sql.replace("{{ ref('mart_cycles') }}", "mart_cycles")
        .replace('{{ ref("mart_cycles") }}', "mart_cycles")
        .replace("{{ ref('stg_cycle_edges') }}", "stg_cycle_edges")
        .replace('{{ ref("stg_cycle_edges") }}', "stg_cycle_edges")
    )

    # 1. Must pass (0 rows) on valid end_ts mart_cycles
    failing_valid = con.execute(rendered).fetchall()
    assert len(failing_valid) == 0, f"Valid mart_cycles failed singular test: {failing_valid}"

    # 2. Must FAIL (>0 rows) if a row has leaked start_ts PIT count (like C_FAST_EARLY_CLOSE getting 4 instead of 1)
    con.execute("UPDATE mart_cycles SET account_cycles_pit = 4, pts_repeat_pit = 45, risk_score_pit = 55 WHERE cycle_key = 'C_FAST_EARLY_CLOSE'")
    failing_buggy = con.execute(rendered).fetchall()
    con.close()
    assert len(failing_buggy) >= 1, "Singular dbt test failed to catch start_ts PIT leakage!"
