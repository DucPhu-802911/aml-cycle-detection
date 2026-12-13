"""Non-Spark tests for batch currency validation and USD conversion (marts & run paths)."""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from pipeline import marts
from pipeline.config import FX_TO_USD, SUPPORTED_CURRENCIES, convert_to_usd, fx_case_sql

ORIG_15_CURRENCIES: tuple[str, ...] = (
    "US Dollar",
    "Euro",
    "UK Pound",
    "Swiss Franc",
    "Canadian Dollar",
    "Australian Dollar",
    "Shekel",
    "Saudi Riyal",
    "Brazil Real",
    "Yuan",
    "Mexican Peso",
    "Rupee",
    "Ruble",
    "Yen",
    "Bitcoin",
)

EXPECTED_RATES: dict[str, float] = {
    "US Dollar": 1.0,
    "Euro": 1.1718,
    "UK Pound": 1.2917,
    "Swiss Franc": 1.0929,
    "Canadian Dollar": 0.7580,
    "Australian Dollar": 0.7078,
    "Shekel": 0.2961,
    "Saudi Riyal": 0.2666,
    "Brazil Real": 0.1771,
    "Yuan": 0.1493,
    "Mexican Peso": 0.0473,
    "Rupee": 0.0136,
    "Ruble": 0.0129,
    "Yen": 0.0095,
    "Bitcoin": 11881.62,
    "VND": 1.0 / 25959.0,
}


def _write_cycle_fixture(tmp_path: Path, edges_df: pd.DataFrame) -> Path:
    edges_df.to_parquet(tmp_path / "cycle_edges.parquet", index=False)
    pd.DataFrame({
        "tx_id": pd.Series(dtype="int64"),
        "pattern_id": pd.Series(dtype="int32"),
        "pattern_type": pd.Series(dtype="str"),
        "pattern_desc": pd.Series(dtype="str"),
        "in_clean_data": pd.Series(dtype="bool"),
    }).to_parquet(tmp_path / "patterns.parquet", index=False)
    return tmp_path


def _cycle_rows(cycle_key: str, tx_start: int, amount: float, cur_paid: str | None, cur_recv: str | None) -> list[dict]:
    return [
        {
            "cycle_key": cycle_key,
            "hops": 2,
            "step": 1,
            "tx_id": tx_start,
            "src": "1_A",
            "dst": "2_B",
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
            "src": "2_B",
            "dst": "1_A",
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


def test_marts_unknown_and_null_currency_raises(tmp_path: Path):
    """pipeline.marts.build must raise on unknown/NULL currencies instead of falling back to 1.0 USD."""
    assert "ELSE 1.0" not in marts.FX_CASE
    assert marts.FX_CASE == fx_case_sql("currency_out")

    # 1,000,000 of an unknown currency must NEVER silently become 1,000,000 USD
    bad_dir = tmp_path / "unknown"
    bad_dir.mkdir()
    ce_bad = pd.DataFrame(
        _cycle_rows("C_BAD", 100, 1_000_000.0, "ZZZ_UNKNOWN", "US Dollar")
        + _cycle_rows("C_RECV", 200, 500.0, "US Dollar", "BAD_RECV")
    )
    _write_cycle_fixture(bad_dir, ce_bad)

    with pytest.raises(ValueError) as exc_info:
        marts.build(str(bad_dir), window_hours=24)
    msg = str(exc_info.value)
    assert "ZZZ_UNKNOWN" in msg
    assert "BAD_RECV" in msg
    assert "(2)" in msg
    for cur in ("US Dollar", "VND"):
        assert cur in msg

    # NULL currency must also raise
    null_dir = tmp_path / "null_cur"
    null_dir.mkdir()
    ce_null = pd.DataFrame(_cycle_rows("C_NULL", 300, 1_000_000.0, None, "US Dollar"))
    _write_cycle_fixture(null_dir, ce_null)

    with pytest.raises(ValueError) as exc_null:
        marts.build(str(null_dir), window_hours=24)
    assert "NULL" in str(exc_null.value)


def test_run_round_trip_unknown_and_null_currency_raises():
    """pipeline.run.round_trip_transactions must raise on unknown/NULL currencies instead of fillna(1.0)."""
    from pipeline.run import round_trip_transactions

    ce_bad = pd.DataFrame(_cycle_rows("C_BAD", 100, 1_000_000.0, "ZZZ_UNKNOWN", "US Dollar"))
    with pytest.raises(ValueError) as exc_info:
        round_trip_transactions(ce_bad, window_hours=24)
    msg = str(exc_info.value)
    assert "ZZZ_UNKNOWN" in msg
    assert "(2)" in msg

    ce_bad_recv = pd.DataFrame(_cycle_rows("C_RECV", 200, 1_000.0, "US Dollar", "BAD_RECV"))
    with pytest.raises(ValueError) as exc_recv:
        round_trip_transactions(ce_bad_recv, window_hours=24)
    assert "BAD_RECV" in str(exc_recv.value)

    ce_null = pd.DataFrame(_cycle_rows("C_NULL", 300, 1_000_000.0, None, "US Dollar"))
    with pytest.raises(ValueError) as exc_null:
        round_trip_transactions(ce_null, window_hours=24)
    assert "NULL" in str(exc_null.value)


def test_marts_and_run_all_15_original_currencies_and_vnd_exact(tmp_path: Path):
    """All 15 original currencies plus VND must convert identically to config.convert_to_usd in marts and run."""
    from pipeline.run import round_trip_transactions

    all_currencies = ORIG_15_CURRENCIES + ("VND",)
    assert SUPPORTED_CURRENCIES == all_currencies
    for cur in all_currencies:
        assert FX_TO_USD[cur] == pytest.approx(EXPECTED_RATES[cur], rel=0.0, abs=0.0)

    rows: list[dict] = []
    amount_by_cur: dict[str, float] = {}
    for idx, cur in enumerate(all_currencies):
        amt = 1_000_000.0 if cur == "VND" else 1_000.0 + idx * 10.0
        amount_by_cur[cur] = amt
        rows.extend(_cycle_rows(f"C_{idx:02d}", 1000 + idx * 10, amt, cur, cur))

    ce = pd.DataFrame(rows)
    _write_cycle_fixture(tmp_path, ce)

    # 1. Cycle mart conversion
    con = marts.build(str(tmp_path), window_hours=24)
    mart_rows = dict(con.execute("SELECT currency_out, amount_usd FROM cycles").fetchall())
    con.close()

    assert set(mart_rows.keys()) == set(all_currencies)
    for cur in all_currencies:
        expected_usd = convert_to_usd(amount_by_cur[cur], cur)
        assert mart_rows[cur] == pytest.approx(round(expected_usd, 2), rel=0.0, abs=1e-9)

    # 2. Batch runner round-trip USD conversion & qualifying cycle count
    rt_tx, n_cycles = round_trip_transactions(ce, window_hours=24)
    assert n_cycles == len(all_currencies)
    tx_to_cur = {1000 + idx * 10: cur for idx, cur in enumerate(all_currencies)}
    rt_map = dict(zip(rt_tx["tx_id"], rt_tx["amount_usd"]))
    for tx_id, cur in tx_to_cur.items():
        expected_usd = convert_to_usd(amount_by_cur[cur], cur)
        assert rt_map[tx_id] == pytest.approx(expected_usd, rel=1e-12, abs=0.0)

    # Empty input returns empty DataFrame and 0 qualifying cycles
    empty_rt, empty_n = round_trip_transactions(ce.iloc[0:0], window_hours=24)
    assert len(empty_rt) == 0
    assert empty_n == 0
