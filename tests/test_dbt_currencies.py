"""Regression tests for dbt FX rate sync, VND conversion, and unknown/NULL currency rejection."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

import duckdb
import pandas as pd
import pytest

from pipeline import config, marts
from pipeline.config import FX_TO_USD, SUPPORTED_CURRENCIES, convert_to_usd
from tests.test_batch_currencies import ORIG_15_CURRENCIES

REPO_ROOT = Path(__file__).resolve().parent.parent
DBT_DIR = REPO_ROOT / "dbt"
STG_CYCLE_EDGES_SQL = DBT_DIR / "models" / "staging" / "stg_cycle_edges.sql"
FX_MACRO_SQL = DBT_DIR / "macros" / "fx_to_usd.sql"


def _cycle_rows(
    cycle_key: str,
    tx_start: int,
    amount: float,
    cur_paid: str | None,
    cur_recv: str | None,
    src: str = "1_A",
    dst: str = "2_B",
) -> list[dict]:
    return [
        {
            "cycle_key": cycle_key,
            "hops": 2,
            "step": 1,
            "tx_id": tx_start,
            "src": src,
            "dst": dst,
            "ts": "2022-09-05 08:00",
            "amount_paid": amount,
            "currency_paid": cur_paid,
            "amount_received": amount,
            "currency_received": cur_recv,
            "payment_format": "ACH",
            "label": 0,
            "gap_h": 0.0,
        },
        {
            "cycle_key": cycle_key,
            "hops": 2,
            "step": 2,
            "tx_id": tx_start + 1,
            "src": dst,
            "dst": src,
            "ts": "2022-09-05 09:00",
            "amount_paid": amount,
            "currency_paid": cur_paid,
            "amount_received": amount,
            "currency_received": cur_recv,
            "payment_format": "ACH",
            "label": 0,
            "gap_h": 1.0,
        },
    ]


def _write_dbt_fixture(data_dir: Path, edges_df: pd.DataFrame) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    edges_df.to_parquet(data_dir / "cycle_edges.parquet", index=False)
    pd.DataFrame({
        "tx_id": pd.Series(dtype="int64"),
        "pattern_id": pd.Series(dtype="int32"),
        "pattern_type": pd.Series(dtype="str"),
        "pattern_desc": pd.Series(dtype="str"),
        "in_clean_data": pd.Series(dtype="bool"),
    }).to_parquet(data_dir / "patterns.parquet", index=False)

    all_accs = sorted(set(edges_df["src"]) | set(edges_df["dst"]))
    pd.DataFrame({
        "account": all_accs,
        "bank_name": ["Test Bank"] * len(all_accs),
        "entity_id": [f"E{i}" for i in range(len(all_accs))],
        "entity_name": [f"Entity {i}" for i in range(len(all_accs))],
        "out_degree": [10] * len(all_accs),
        "in_degree": [10] * len(all_accs),
    }).to_parquet(data_dir / "accounts.parquet", index=False)

    pd.DataFrame({
        "alert_id": ["FO-00001"],
        "typology": ["FAN_OUT"],
        "account": [all_accs[0]],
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

    return data_dir


def _run_dbt_build(tmp_path: Path, case_name: str, data_dir: Path) -> tuple[subprocess.CompletedProcess[str], Path]:
    dbt_exe = Path(sys.executable).parent / ("dbt.exe" if os.name == "nt" else "dbt")
    if not dbt_exe.exists():
        pytest.skip("dbt CLI not installed in this Python environment")

    work_dir = tmp_path / f"dbt_{case_name}"
    profile_dir = work_dir / "profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    db_file = work_dir / "marts.duckdb"
    (profile_dir / "profiles.yml").write_text(
        f"aml_duckdb:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: '{db_file.as_posix()}'\n      threads: 2\n",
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
            str(work_dir / "target"),
            "--log-path",
            str(work_dir / "logs"),
        ],
        cwd=str(DBT_DIR),
        env=env,
        capture_output=True,
        text=True,
    )
    return res, db_file


def test_dbt_fx_macro_in_sync_with_config_and_no_fallback():
    """dbt FX macro must stay in exact sync with pipeline.config.FX_TO_USD with no ELSE 1.0 fallback."""
    assert hasattr(config, "render_dbt_fx_macro"), "pipeline.config.render_dbt_fx_macro must exist"
    assert FX_MACRO_SQL.exists(), (
        f"Missing generated dbt FX macro: {FX_MACRO_SQL}. "
        "Regenerate with: python -m pipeline.config --write-dbt-macro"
    )

    macro_text = FX_MACRO_SQL.read_text(encoding="utf-8")
    assert macro_text == config.render_dbt_fx_macro(), (
        "dbt/macros/fx_to_usd.sql is out of sync with pipeline/config.py FX_TO_USD. "
        "Regenerate with: python -m pipeline.config --write-dbt-macro"
    )
    assert "ELSE NULL" in macro_text
    assert not re.search(r"\bELSE\s+1(\.0)?\b", macro_text, re.IGNORECASE)
    for cur in SUPPORTED_CURRENCIES:
        assert f"'{cur}'" in macro_text
    assert "'VND'" in macro_text

    stg_sql = STG_CYCLE_EDGES_SQL.read_text(encoding="utf-8")
    assert "fx_rate_to_usd" in stg_sql
    assert not re.search(r"\bELSE\s+1(\.0)?\b", stg_sql, re.IGNORECASE)

    # No SQL file anywhere under dbt/ may contain an ELSE 1 / ELSE 1.0 fallback
    for sql_file in DBT_DIR.rglob("*.sql"):
        if "target" in sql_file.parts or "dbt_packages" in sql_file.parts:
            continue
        text = sql_file.read_text(encoding="utf-8")
        assert not re.search(r"\bELSE\s+1(\.0)?\b", text, re.IGNORECASE), (
            f"Unexpected ELSE 1 fallback in {sql_file.relative_to(REPO_ROOT)}"
        )


def test_dbt_fx_macro_regenerate_cli_and_sync_error_message(tmp_path: Path, monkeypatch):
    """python -m pipeline.config --write-dbt-macro regenerates the macro and is named in sync failures."""
    out_file = tmp_path / "fx_to_usd.sql"
    res = subprocess.run(
        [sys.executable, "-m", "pipeline.config", "--write-dbt-macro", "--output", str(out_file)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Regenerate command failed:\n{res.stdout}\n{res.stderr}"
    assert out_file.exists(), "Regenerate command did not write the output file"
    assert out_file.read_text(encoding="utf-8") == config.render_dbt_fx_macro()

    stale_file = tmp_path / "stale_fx_to_usd.sql"
    stale_file.write_text("-- stale macro\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "FX_MACRO_SQL", stale_file)
    with pytest.raises(AssertionError, match=r"python -m pipeline\.config --write-dbt-macro"):
        test_dbt_fx_macro_in_sync_with_config_and_no_fallback()


def test_dbt_stg_cycle_edges_all_16_currencies_and_vnd_duckdb(tmp_path: Path):
    """Pure DuckDB check of stg_cycle_edges SQL + macro: all 15 currencies + VND match config; unknown/NULL -> NULL."""
    assert FX_MACRO_SQL.exists(), f"Missing generated dbt FX macro: {FX_MACRO_SQL}"
    macro_text = FX_MACRO_SQL.read_text(encoding="utf-8")
    case_match = re.search(
        r"\{%\s*macro\s+fx_rate_to_usd\(col\)\s*-?%\}(.*?)\{%-?\s*endmacro\s*%\}",
        macro_text,
        re.DOTALL,
    )
    assert case_match is not None, "fx_rate_to_usd macro definition not found"
    case_expr = case_match.group(1).strip().replace("{{ col }}", "currency_paid")

    all_currencies = ORIG_15_CURRENCIES + ("VND",)
    rows: list[dict] = []
    amount_by_cur: dict[str, float] = {}
    for idx, cur in enumerate(all_currencies):
        amt = 1_000_000.0 if cur == "VND" else 1_000.0 + idx * 10.0
        amount_by_cur[cur] = amt
        rows.extend(_cycle_rows(f"C_{idx:02d}", 1000 + idx * 10, amt, cur, cur))
    rows.extend(_cycle_rows("C_UNKNOWN", 9000, 1_000_000.0, "ZZZ_UNKNOWN", "US Dollar"))
    rows.extend(_cycle_rows("C_NULL", 9100, 1_000_000.0, None, "US Dollar"))

    data_dir = _write_dbt_fixture(tmp_path / "duckdb_check", pd.DataFrame(rows))
    stg_sql = STG_CYCLE_EDGES_SQL.read_text(encoding="utf-8")
    rendered = re.sub(
        r"\{\{\s*fx_rate_to_usd\(['\"]currency_paid['\"]\)\s*\}\}",
        case_expr,
        stg_sql,
    )
    rendered = re.sub(
        r"\{\{\s*env_var\([^)]+\)\s*\}\}",
        data_dir.as_posix(),
        rendered,
    )

    con = duckdb.connect(":memory:")
    result = dict(
        con.execute(f"SELECT cycle_key, amount_usd FROM ({rendered}) WHERE step = 1").fetchall()
    )
    con.close()

    for idx, cur in enumerate(all_currencies):
        expected_usd = round(convert_to_usd(amount_by_cur[cur], cur), 2)
        assert result[f"C_{idx:02d}"] == pytest.approx(expected_usd, rel=0.0, abs=1e-9)
    # 1,000,000 VND must convert to 38.52 USD, never 1,000,000 USD
    assert result[f"C_{all_currencies.index('VND'):02d}"] == pytest.approx(38.52, rel=0.0, abs=1e-9)
    # Unknown and NULL currencies must evaluate to NULL, never 1,000,000 USD
    assert result["C_UNKNOWN"] is None
    assert result["C_NULL"] is None


def test_dbt_build_all_15_currencies_and_vnd_parity_with_marts(tmp_path: Path):
    """End-to-end dbt build must convert all 15 original currencies + VND identically to pipeline/marts.py."""
    all_currencies = ORIG_15_CURRENCIES + ("VND",)
    rows: list[dict] = []
    amount_by_cur: dict[str, float] = {}
    for idx, cur in enumerate(all_currencies):
        amt = 1_000_000.0 if cur == "VND" else 1_000.0 + idx * 10.0
        amount_by_cur[cur] = amt
        rows.extend(
            _cycle_rows(f"C_{idx:02d}", 1000 + idx * 10, amt, cur, cur, src=f"1_A{idx}", dst=f"2_B{idx}")
        )

    data_dir = _write_dbt_fixture(tmp_path / "valid_all_16", pd.DataFrame(rows))
    res, db_file = _run_dbt_build(tmp_path, "valid_all_16", data_dir)
    assert res.returncode == 0, f"dbt build failed on valid 16 currencies:\n{res.stdout}\n{res.stderr}"

    con_py = marts.build(str(data_dir), window_hours=24)
    py_usd = dict(con_py.execute("SELECT currency_out, amount_usd FROM cycles").fetchall())
    con_py.close()

    con_dbt = duckdb.connect(str(db_file), read_only=True)
    stg_usd = dict(con_dbt.execute("SELECT currency_paid, amount_usd FROM stg_cycle_edges WHERE step = 1").fetchall())
    mart_usd = dict(con_dbt.execute("SELECT currency_out, amount_usd FROM mart_cycles").fetchall())
    con_dbt.close()

    assert set(stg_usd.keys()) == set(all_currencies)
    assert set(mart_usd.keys()) == set(all_currencies)
    for cur in all_currencies:
        expected = round(convert_to_usd(amount_by_cur[cur], cur), 2)
        assert stg_usd[cur] == pytest.approx(expected, rel=0.0, abs=1e-9)
        assert mart_usd[cur] == pytest.approx(expected, rel=0.0, abs=1e-9)
        assert mart_usd[cur] == pytest.approx(py_usd[cur], rel=0.0, abs=1e-9)
    assert mart_usd["VND"] == pytest.approx(38.52, rel=0.0, abs=1e-9)


@pytest.mark.parametrize(
    ("case_name", "bad_paid", "bad_recv", "expect_null_amount"),
    [
        ("unknown_paid", "ZZZ_UNKNOWN", "US Dollar", True),
        ("unknown_recv", "US Dollar", "BAD_RECV", False),
        ("null_paid", None, "US Dollar", True),
        ("null_recv", "US Dollar", None, False),
    ],
)
def test_dbt_build_fails_on_unknown_or_null_currency(
    tmp_path: Path,
    case_name: str,
    bad_paid: str | None,
    bad_recv: str | None,
    expect_null_amount: bool,
):
    """dbt build must fail on unknown or NULL currency_paid / currency_received and never default to 1.0 USD."""
    rows = _cycle_rows("C_GOOD", 100, 500.0, "US Dollar", "US Dollar", src="1_G1", dst="2_G2") + _cycle_rows(
        "C_BAD", 200, 1_000_000.0, bad_paid, bad_recv, src="1_B1", dst="2_B2"
    )
    data_dir = _write_dbt_fixture(tmp_path / case_name, pd.DataFrame(rows))
    res, db_file = _run_dbt_build(tmp_path, case_name, data_dir)

    assert res.returncode != 0, (
        f"dbt build unexpectedly succeeded for {case_name} (paid={bad_paid!r}, recv={bad_recv!r}):\n{res.stdout}"
    )

    if expect_null_amount and db_file.exists():
        con = duckdb.connect(str(db_file), read_only=True)
        bad_amounts = [
            r[0]
            for r in con.execute(
                "SELECT amount_usd FROM stg_cycle_edges WHERE cycle_key = 'C_BAD'"
            ).fetchall()
        ]
        con.close()
        assert bad_amounts == [None, None], f"Expected NULL amount_usd for {case_name}, got {bad_amounts}"
