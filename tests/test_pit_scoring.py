"""Tests for Point-in-Time (PIT) cycle risk scoring (A2).

A cycle is knowable only when it CLOSES (end_ts), so a PIT risk score at time t = cycle.end_ts
must count only cycles that have closed within the trailing 7-day window:
    b.end_ts <= a.end_ts AND b.end_ts >= a.end_ts - INTERVAL 7 DAYS
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import duckdb
import pandas as pd
import pytest

from pipeline import marts

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_cycle_edges(cycles_spec: list[tuple[str, list[tuple[str, str, str]], str]]) -> pd.DataFrame:
    """Build a cycle_edges DataFrame matching Spark's to_long() output.

    cycles_spec items: (cycle_key, [(src, dst, 'YYYY-MM-DD HH:MM'), ...], payment_format)
    """
    rows = []
    tx_id = 1000
    for cycle_key, legs, fmt in cycles_spec:
        hops = len(legs)
        prev_ts = None
        for step, (src, dst, ts_str) in enumerate(legs, start=1):
            tx_id += 1
            cur_ts = pd.Timestamp(ts_str)
            gap_h = 0.0 if prev_ts is None else (cur_ts - prev_ts).total_seconds() / 3600.0
            prev_ts = cur_ts
            rows.append({
                "cycle_key": cycle_key,
                "hops": hops,
                "step": step,
                "tx_id": tx_id,
                "src": src,
                "dst": dst,
                "ts": ts_str,
                "amount_paid": 1000.0,
                "currency_paid": "US Dollar",
                "amount_received": 1000.0,
                "currency_received": "US Dollar",
                "payment_format": fmt,
                "label": 0,
                "gap_h": gap_h,
            })
    return pd.DataFrame(rows)


def _write_pit_fixture(tmp_path: Path) -> Path:
    """Create a fixture that distinguishes start_ts vs end_ts PIT counting.

    Group 1 (future-leakage trap on account 1_A):
      - C_LATE_1: starts 00:00, closes 20:00
      - C_LATE_2: starts 01:00, closes 21:00
      - C_LATE_3: starts 02:00, closes 22:00
      - C_FAST_EARLY_CLOSE: starts 03:00, closes 04:00 (duration 1h < 8h)
      At C_FAST_EARLY_CLOSE.end_ts (04:00), C_LATE_1..3 have NOT closed yet -> pit count must be 1,
      NOT 4 (which buggy start_ts <= 03:00 would report).

    Group 2 (already-closed cycles that started later, on account 2_X):
      - C_LONG_OPEN: starts 00:00, closes 10:00 (duration 10h >= 8h)
      - C_QUICK_1: starts 01:00, closes 02:00
      - C_QUICK_2: starts 02:00, closes 03:00
      - C_QUICK_3: starts 03:00, closes 04:00
      At C_LONG_OPEN.end_ts (10:00), C_QUICK_1..3 HAVE already closed -> pit count must be 4,
      NOT 1 (which buggy start_ts <= 00:00 would report).

    Group 3 (7-day window boundary measured by end_ts, on account 3_W):
      - C_TOO_OLD: 2-hop, starts 2022-09-01 00:00, closes 2022-09-01 05:00 (> 7d before 2022-09-08 06:00)
      - C_IN_WINDOW_BY_END: 3-hop, starts 2022-08-31 12:00, mid 2022-09-01 06:00, closes 2022-09-01 12:00
        (start_ts is > 7d before 2022-09-08 06:00, but end_ts is 6d 18h before -> INSIDE 7d window!)
      - C_RECENT_1: starts 2022-09-07 00:00, closes 2022-09-07 01:00
      - C_RECENT_2: starts 2022-09-07 02:00, closes 2022-09-07 03:00
      - C_TARGET: starts 2022-09-08 05:00, closes 2022-09-08 06:00
      At C_TARGET.end_ts (2022-09-08 06:00), exactly 4 cycles closed in [2022-09-01 06:00, 2022-09-08 06:00]:
      C_IN_WINDOW_BY_END, C_RECENT_1, C_RECENT_2, C_TARGET (C_TOO_OLD excluded).
    """
    specs = [
        # Group 1
        ("C_LATE_1", [("1_A", "1_B1", "2022-09-05 00:00"), ("1_B1", "1_A", "2022-09-05 20:00")], "Cheque"),
        ("C_LATE_2", [("1_A", "1_B2", "2022-09-05 01:00"), ("1_B2", "1_A", "2022-09-05 21:00")], "Cheque"),
        ("C_LATE_3", [("1_A", "1_B3", "2022-09-05 02:00"), ("1_B3", "1_A", "2022-09-05 22:00")], "Cheque"),
        ("C_FAST_EARLY_CLOSE", [("1_A", "1_B4", "2022-09-05 03:00"), ("1_B4", "1_A", "2022-09-05 04:00")], "Cheque"),
        # Group 2
        ("C_LONG_OPEN", [("2_X", "2_Y0", "2022-09-05 00:00"), ("2_Y0", "2_X", "2022-09-05 10:00")], "Cheque"),
        ("C_QUICK_1", [("2_X", "2_Y1", "2022-09-05 01:00"), ("2_Y1", "2_X", "2022-09-05 02:00")], "Cheque"),
        ("C_QUICK_2", [("2_X", "2_Y2", "2022-09-05 02:00"), ("2_Y2", "2_X", "2022-09-05 03:00")], "Cheque"),
        ("C_QUICK_3", [("2_X", "2_Y3", "2022-09-05 03:00"), ("2_Y3", "2_X", "2022-09-05 04:00")], "Cheque"),
        # Group 3
        ("C_TOO_OLD", [("3_W", "3_Z0", "2022-09-01 00:00"), ("3_Z0", "3_W", "2022-09-01 05:00")], "Cheque"),
        (
            "C_IN_WINDOW_BY_END",
            [
                ("3_W", "3_Z1", "2022-08-31 12:00"),
                ("3_Z1", "3_Z2", "2022-09-01 06:00"),
                ("3_Z2", "3_W", "2022-09-01 12:00"),
            ],
            "Cheque",
        ),
        ("C_RECENT_1", [("3_W", "3_Z3", "2022-09-07 00:00"), ("3_Z3", "3_W", "2022-09-07 01:00")], "Cheque"),
        ("C_RECENT_2", [("3_W", "3_Z4", "2022-09-07 02:00"), ("3_Z4", "3_W", "2022-09-07 03:00")], "Cheque"),
        ("C_TARGET", [("3_W", "3_Z5", "2022-09-08 05:00"), ("3_Z5", "3_W", "2022-09-08 06:00")], "Cheque"),
    ]
    ce = _make_cycle_edges(specs)
    ce.to_parquet(tmp_path / "cycle_edges.parquet", index=False)

    # Empty patterns table with matching schema
    pd.DataFrame({
        "tx_id": pd.Series(dtype="int64"),
        "pattern_id": pd.Series(dtype="int32"),
        "pattern_type": pd.Series(dtype="str"),
        "pattern_desc": pd.Series(dtype="str"),
        "in_clean_data": pd.Series(dtype="bool"),
    }).to_parquet(tmp_path / "patterns.parquet", index=False)

    # Accounts table covering every account in cycle_edges (for dbt relationship tests)
    all_accs = sorted(set(ce["src"]) | set(ce["dst"]))
    pd.DataFrame({
        "account": all_accs,
        "bank_name": ["Test Bank"] * len(all_accs),
        "entity_id": [f"E{i}" for i in range(len(all_accs))],
        "entity_name": [f"Entity {i}" for i in range(len(all_accs))],
        "out_degree": [10] * len(all_accs),
        "in_degree": [10] * len(all_accs),
    }).to_parquet(tmp_path / "accounts.parquet", index=False)

    return tmp_path


def test_pipeline_marts_pit_counts_closed_cycles_only(tmp_path: Path):
    """PIT score must count only cycles with end_ts <= a.end_ts (and >= a.end_ts - 7 days)."""
    data_dir = _write_pit_fixture(tmp_path)
    con = marts.build(str(data_dir), window_hours=24)
    rows = {
        r[0]: {"pit_n": r[1], "batch_n": r[2], "pts_pit": r[3], "score_pit": r[4]}
        for r in con.execute(
            "SELECT cycle_key, account_cycles_pit, account_cycles_batch, pts_repeat_pit, risk_score_pit FROM cycles"
        ).fetchall()
    }
    con.close()

    # Group 1: C_FAST_EARLY_CLOSE closed at 04:00 before C_LATE_1..3 closed (20:00..22:00)
    assert rows["C_FAST_EARLY_CLOSE"]["pit_n"] == 1
    assert rows["C_FAST_EARLY_CLOSE"]["pts_pit"] == 0
    assert rows["C_FAST_EARLY_CLOSE"]["score_pit"] == 10  # fast (<8h) only
    assert rows["C_FAST_EARLY_CLOSE"]["batch_n"] == 4
    # By contrast, C_LATE_3 closed last (22:00) when all 4 cycles had closed
    assert rows["C_LATE_3"]["pit_n"] == 4
    assert rows["C_LATE_3"]["pts_pit"] == 45

    # Group 2: C_LONG_OPEN closed at 10:00 AFTER C_QUICK_1..3 closed (02:00..04:00)
    assert rows["C_LONG_OPEN"]["pit_n"] == 4
    assert rows["C_LONG_OPEN"]["pts_pit"] == 45
    assert rows["C_LONG_OPEN"]["score_pit"] == 45
    # C_QUICK_1 closed first at 02:00 (only itself closed so far)
    assert rows["C_QUICK_1"]["pit_n"] == 1

    # Group 3: 7-day trailing window anchored at end_ts
    assert rows["C_TARGET"]["pit_n"] == 4
    assert rows["C_TARGET"]["pts_pit"] == 45
    assert rows["C_TARGET"]["batch_n"] == 5


def test_dbt_mart_cycles_pit_counts_closed_cycles_only(tmp_path: Path):
    """dbt mart_cycles must also enforce end_ts <= a.end_ts within trailing 7 days."""
    data_dir = _write_pit_fixture(tmp_path)
    # Minimal typology parquets so dbt models that read them can compile if invoked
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

    dbt_exe = Path(sys.executable).parent / ("dbt.exe" if os.name == "nt" else "dbt")
    if not dbt_exe.exists():
        pytest.skip("dbt CLI not installed in this Python environment")

    profile_dir = tmp_path / "dbt_profile"
    profile_dir.mkdir()
    db_file = (tmp_path / "dbt_test.duckdb").as_posix()
    (profile_dir / "profiles.yml").write_text(
        f"aml_duckdb:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: '{db_file}'\n      threads: 2\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["DBT_DATA_DIR"] = data_dir.as_posix()
    res = subprocess.run(
        [
            str(dbt_exe),
            "run",
            "--profiles-dir",
            str(profile_dir),
            "--target-path",
            str(tmp_path / "dbt_target"),
            "--log-path",
            str(tmp_path / "dbt_logs"),
            "--select",
            "stg_cycle_edges",
            "mart_cycles",
        ],
        cwd=str(REPO_ROOT / "dbt"),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"dbt run failed:\n{res.stdout}\n{res.stderr}"

    con = duckdb.connect(db_file, read_only=True)
    rows = {
        r[0]: {"pit_n": r[1], "batch_n": r[2], "score_pit": r[3]}
        for r in con.execute(
            "SELECT cycle_key, account_cycles_pit, account_cycles_batch, risk_score_pit FROM mart_cycles"
        ).fetchall()
    }
    con.close()

    assert rows["C_FAST_EARLY_CLOSE"]["pit_n"] == 1
    assert rows["C_FAST_EARLY_CLOSE"]["score_pit"] == 10
    assert rows["C_LONG_OPEN"]["pit_n"] == 4
    assert rows["C_TARGET"]["pit_n"] == 4
