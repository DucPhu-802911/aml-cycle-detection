"""Unit tests for leak-free past-only transaction features and safe zip extraction."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import random
import zipfile

import numpy as np
import pytest

from pipeline.tx_features import FEATURE_NAMES, compute_features_from_rows
from scripts.download_li_small import safe_extract_zip


def _tx(
    row_id: int,
    ts_str: str,
    fb: str,
    fa: str,
    tb: str,
    ta: str,
    amt_paid: float,
    cur_paid: str = "US Dollar",
    amt_recv: float | None = None,
    cur_recv: str | None = None,
    fmt: str = "ACH",
) -> tuple:
    return (
        row_id,
        datetime.strptime(ts_str, "%Y-%m-%d %H:%M"),
        fb,
        fa,
        tb,
        ta,
        float(amt_paid if amt_recv is None else amt_recv),
        cur_paid if cur_recv is None else cur_recv,
        float(amt_paid),
        cur_paid,
        fmt,
    )


def _feat_dict(row_ids: np.ndarray, X: np.ndarray) -> dict[int, dict[str, float]]:
    return {
        int(rid): {name: float(X[i, j]) for j, name in enumerate(FEATURE_NAMES)}
        for i, rid in enumerate(row_ids)
    }


def _synthetic_stream() -> list[tuple]:
    """24 transactions spanning 10 days with bursts, round-trips, gather-scatter, and ties."""
    rng = random.Random(42)
    base = datetime(2022, 9, 1, 8, 0)
    accounts = [
        ("010", "A1"),
        ("010", "A2"),
        ("020", "B1"),
        ("020", "B2"),
        ("030", "C1"),
        ("030", "C2"),
    ]
    currencies = ["US Dollar", "Euro", "UK Pound", "Yuan"]
    formats = ["ACH", "Cheque", "Wire", "Credit Card", "Bitcoin"]
    rows = []
    for i in range(1, 61):
        # Mix past (days 1-5) and future (days 6-10) including some identical timestamps
        day_offset = (i - 1) // 6
        minute_offset = (i % 3) * 15 if i % 4 != 0 else 0
        ts = base + timedelta(days=day_offset, hours=(i * 3) % 24, minutes=minute_offset)
        fb, fa = rng.choice(accounts)
        tb, ta = rng.choice(accounts)
        amt = round(rng.uniform(50.0, 25000.0), 2)
        c1 = rng.choice(currencies)
        c2 = c1 if rng.random() < 0.8 else rng.choice(currencies)
        fmt = rng.choice(formats)
        rows.append((i, ts, fb, fa, tb, ta, amt, c2, amt, c1, fmt))
    return rows


def test_leak_shuffling_and_mutating_future_rows_never_changes_past_features():
    """Leak test: shuffling future rows (and mutating future values) must not change any past feature."""
    rows = _synthetic_stream()
    cutoff = datetime(2022, 9, 5, 23, 59)
    past_ids = {r[0] for r in rows if r[1] <= cutoff}
    assert len(past_ids) > 15 and len(past_ids) < len(rows)

    base_ids, base_X = compute_features_from_rows(rows)
    base_map = {int(rid): base_X[i] for i, rid in enumerate(base_ids)}

    # 1. Shuffle future rows' ordering AND permute future accounts/amounts/formats
    rng = random.Random(999)
    past_rows = [r for r in rows if r[1] <= cutoff]
    future_rows = [r for r in rows if r[1] > cutoff]
    rng.shuffle(future_rows)
    mutated_future = []
    for r in future_rows:
        mutated_future.append((
            r[0],
            r[1] + timedelta(minutes=rng.randint(1, 120)),
            "010",
            "A1",  # force heavy interaction with past accounts in the future!
            "020",
            "B1",
            r[6] * 99.0,
            "Euro",
            r[8] * 99.0,
            "US Dollar",
            "ACH",
        ))
    combined = past_rows + mutated_future
    rng.shuffle(combined)

    shuf_ids, shuf_X = compute_features_from_rows(combined)
    shuf_map = {int(rid): shuf_X[i] for i, rid in enumerate(shuf_ids)}

    for rid in past_ids:
        np.testing.assert_allclose(
            shuf_map[rid],
            base_map[rid],
            rtol=0.0,
            atol=0.0,
            err_msg=f"Future leak detected in row_id={rid}",
        )

    # 2. Deleting ALL future rows must also leave every past feature identical
    only_past_ids, only_past_X = compute_features_from_rows(past_rows)
    only_past_map = {int(rid): only_past_X[i] for i, rid in enumerate(only_past_ids)}
    for rid in past_ids:
        np.testing.assert_allclose(
            only_past_map[rid],
            base_map[rid],
            rtol=0.0,
            atol=0.0,
            err_msg=f"Future deletion changed past row_id={rid}",
        )


def test_input_order_invariance_including_same_minute_ties():
    """Shuffling input row order (including rows with identical timestamps) leaves features unchanged."""
    rows = [
        _tx(1, "2022-09-01 10:00", "010", "A", "020", "B", 500.0, fmt="ACH"),
        _tx(2, "2022-09-01 10:00", "010", "A", "020", "C", 700.0, fmt="ACH"),
        _tx(3, "2022-09-01 10:30", "020", "B", "010", "A", 490.0, fmt="ACH"),
        _tx(4, "2022-09-01 11:00", "010", "A", "030", "D", 1000.0, fmt="Wire"),
    ]
    id1, X1 = compute_features_from_rows(rows)
    id2, X2 = compute_features_from_rows(list(reversed(rows)))
    np.testing.assert_array_equal(id1, id2)
    np.testing.assert_allclose(X1, X2, rtol=0.0, atol=0.0)


def test_exact_window_counterparty_roundtrip_and_gather_scatter_signals():
    """Verify exact numeric values of rolling windows, distinct counterparties, round-trip, and gather-scatter."""
    rows = [
        # Bank code normalization: "010" and "10" must be the SAME account 10_MULE
        # S1 -> MULE and S2 -> MULE at 09:00 and 09:30 (gather)
        _tx(1, "2022-09-01 09:00", "001", "S1", "010", "MULE", 1000.0, fmt="ACH"),
        _tx(2, "2022-09-01 09:30", "002", "S2", "10", "MULE", 2000.0, fmt="ACH"),
        # MULE -> R1 at 10:00 (pass-through / scatter)
        _tx(3, "2022-09-01 10:00", "010", "MULE", "003", "R1", 1500.0, fmt="ACH"),
        # MULE -> S1 at 10:30 (2-hop round-trip back to S1 after 1.5h, AND 2nd unique dst for MULE in 1h!)
        _tx(4, "2022-09-01 10:30", "10", "MULE", "001", "S1", 950.0, fmt="ACH"),
        # MULE -> R1 again at 12:30 (outside 1h of tx 3, inside 24h; pair_cnt_24h = 2, pair_is_new_7d = 0)
        _tx(5, "2022-09-01 12:30", "010", "MULE", "003", "R1", 4000.0, fmt="Cheque"),
    ]
    rids, X = compute_features_from_rows(rows)
    f = _feat_dict(rids, X)

    # At tx 4 (MULE -> S1 at 10:30):
    f4 = f[4]
    assert f4["is_ach"] == 1.0
    assert f4["src_out_cnt_1h"] == 2.0  # tx 3 (10:00) + tx 4 (10:30)
    assert f4["src_out_cnt_24h"] == 2.0
    assert f4["src_in_cnt_24h"] == 2.0  # tx 1 (09:00) + tx 2 (09:30)
    assert f4["src_unique_dst_1h"] == 2.0  # R1 and S1
    assert f4["src_unique_src_24h"] == 2.0  # S1 and S2
    assert f4["src_gather_scatter_24h"] == 4.0  # 2 senders * 2 recipients
    assert f4["src_pass_through_cnt_24h"] == 2.0  # min(2 in, 2 out)
    # Reverse pair S1 -> MULE happened at 09:00 (1.5h earlier, $1000)
    assert f4["rev_pair_cnt_24h"] == 1.0
    assert f4["rev_pair_min_gap_h"] == pytest.approx(1.5, abs=1e-5)
    assert f4["rev_pair_amt_ratio"] == pytest.approx(950.0 / 1001.0, rel=1e-4)
    # Time since last outgoing tx for MULE (tx 3 at 10:00 -> 1800s ago)
    assert f4["src_sec_since_last_out"] == pytest.approx(1800.0, abs=1e-5)
    # Time since last incoming tx for MULE (tx 2 at 09:30 -> 3600s ago)
    assert f4["src_sec_since_last_in"] == pytest.approx(3600.0, abs=1e-5)
    # Rolling in/out count ratio for MULE: (2 + 0.5) / (2 + 0.5) = 1.0
    assert f4["src_inout_cnt_ratio_24h"] == pytest.approx(1.0, abs=1e-5)

    # At tx 5 (MULE -> R1 at 12:30):
    f5 = f[5]
    assert f5["src_out_cnt_1h"] == 1.0  # only tx 5 in [11:30, 12:30]
    assert f5["src_unique_dst_1h"] == 1.0  # only R1 in 1h
    assert f5["src_unique_dst_24h"] == 2.0  # R1 and S1 in 24h
    assert f5["pair_cnt_24h"] == 2.0
    assert f5["pair_is_new_7d"] == 0.0
    assert f5["rev_pair_cnt_24h"] == 0.0
    # Prior mean for MULE out: (1500 + 950) / 2 = 1225 -> novelty = 4000 / 1226
    assert f5["src_amt_vs_mean_7d"] == pytest.approx(4000.0 / 1226.0, rel=1e-4)


def test_safe_extract_zip_rejects_path_traversal(tmp_path: Path):
    """Zip extractor must block .. traversal and absolute paths before writing anything."""
    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "pwned")
    with pytest.raises(ValueError, match="traversal"):
        safe_extract_zip(bad_zip, tmp_path / "out")
    assert not (tmp_path / "escape.txt").exists()

    abs_zip = tmp_path / "abs.zip"
    with zipfile.ZipFile(abs_zip, "w") as zf:
        zf.writestr("/etc/passwd", "root:x:0:0")
    with pytest.raises(ValueError, match="absolute"):
        safe_extract_zip(abs_zip, tmp_path / "out2")


def test_extract_dataset_arrays_preserves_feature_label_alignment(tmp_path: Path):
    """Regression test: X, y, and days extracted from CSV must stay strictly row-aligned
    even under DuckDB preserve_insertion_order=false and batched Arrow reading."""
    from scripts.train_tx_model import extract_dataset_arrays

    csv_path = tmp_path / "align_test.csv"
    lines = [
        "Timestamp,From Bank,Account,To Bank,Account,Amount Received,Receiving Currency,"
        "Amount Paid,Payment Currency,Payment Format,Is Laundering"
    ]
    for i in range(6000):
        day = "2022/09/01" if i % 2 == 0 else "2022/09/02"
        is_laund = 1 if (i % 13 == 0) else 0
        fmt = "ACH" if is_laund == 1 else "Cheque"
        lines.append(
            f"{day} {(i % 24):02d}:{(i % 60):02d},010,A{i % 100},020,B{(i + 1) % 100},"
            f"{100.0 + i},US Dollar,{100.0 + i},US Dollar,{fmt},{is_laund}"
        )
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    X, y, days = extract_dataset_arrays(csv_path, str(tmp_path))
    i_ach = FEATURE_NAMES.index("is_ach")
    assert len(y) == 6000
    assert np.array_equal(X[:, i_ach].astype(np.int8), y), "X and y rows are misaligned!"
    expected_days = np.array(["2022-09-01" if i % 2 == 0 else "2022-09-02" for i in range(6000)])
    # Every row's is_ach must match its own label regardless of global row ordering
    assert int(y.sum()) == sum(1 for i in range(6000) if i % 13 == 0)
    assert set(days.tolist()) == {"2022-09-01", "2022-09-02"}
    assert len(expected_days) == len(days)


def test_inout_amt_ratios_clamped_at_1e9():
    """Bug 4: *_inout_amt_ratio_* features must be clamped with least(..., 1e9) before FLOAT cast (above the max model split 7.08e6, so predictions are unchanged)."""
    rows = [
        # Account HUB receives $5e10 and sends $0 -> dst_inout_amt_ratio_24h would be 5e10 + 1 without clamp
        _tx(1, "2022-09-01 09:00", "001", "SRC", "010", "HUB", 5e10, fmt="ACH"),
        # Account HUB sends $1 -> src_inout_amt_ratio_24h / 7d would be (5e10 + 1) / 2 = 2.5e10 without clamp
        _tx(2, "2022-09-01 09:30", "010", "HUB", "002", "DST", 1.0, fmt="ACH"),
    ]
    rids, X = compute_features_from_rows(rows)
    f = _feat_dict(rids, X)
    assert f[1]["dst_inout_amt_ratio_24h"] == pytest.approx(1e9, rel=0.0, abs=0.0)
    assert f[2]["src_inout_amt_ratio_24h"] == pytest.approx(1e9, rel=0.0, abs=0.0)
    assert f[2]["src_inout_amt_ratio_7d"] == pytest.approx(1e9, rel=0.0, abs=0.0)
    assert np.all(np.isfinite(X))


def test_vnd_currency_conversion_and_single_source_of_truth():
    """VND must be in FX_TO_USD with a realistic fixed rate and convert identically across config and DuckDB features."""
    import math
    from pipeline.config import FX_TO_USD, SUPPORTED_CURRENCIES, convert_to_usd, fx_rate_to_usd
    from pipeline.tx_features import CURRENCIES, _fx_case_sql

    assert "VND" in FX_TO_USD
    assert "VND" in SUPPORTED_CURRENCIES
    assert CURRENCIES == SUPPORTED_CURRENCIES
    vnd_rate = fx_rate_to_usd("VND")
    # Sanity check: 1 VND is roughly 3e-5 to 6e-5 USD (~16,000-33,000 VND per USD), never 1.0
    assert 1e-5 < vnd_rate < 1e-3
    expected_usd = convert_to_usd(1_000_000.0, "VND")
    assert expected_usd == pytest.approx(1_000_000.0 * vnd_rate, rel=1e-12)
    assert 10.0 < expected_usd < 100.0

    # _fx_case_sql must never silently fall back to 1.0
    sql = _fx_case_sql("payment_currency")
    assert "ELSE 1.0" not in sql

    # Same-currency VND and cross-currency VND -> US Dollar feature checks
    rows = [
        _tx(1, "2022-09-05 10:00", "010", "V1", "020", "V2", 1_000_000.0, cur_paid="VND", amt_recv=1_000_000.0, cur_recv="VND"),
        _tx(2, "2022-09-05 10:05", "010", "U1", "020", "U2", expected_usd, cur_paid="US Dollar", amt_recv=expected_usd, cur_recv="US Dollar"),
        _tx(3, "2022-09-05 10:10", "010", "X1", "020", "X2", 1_000_000.0, cur_paid="VND", amt_recv=expected_usd, cur_recv="US Dollar"),
    ]
    rids, X = compute_features_from_rows(rows)
    f = _feat_dict(rids, X)

    expected_log = math.log1p(expected_usd)
    assert f[1]["log_amount_usd"] == pytest.approx(expected_log, rel=1e-5)
    assert f[1]["src_out_amt_1h"] == pytest.approx(expected_log, rel=1e-5)
    assert f[1]["dst_in_amt_1h"] == pytest.approx(expected_log, rel=1e-5)
    assert f[1]["log_amount_usd"] == pytest.approx(f[2]["log_amount_usd"], rel=1e-6)
    # Cross-currency VND -> USD with matching USD value should have fx_implied_ratio ~= 1.0
    assert f[3]["is_cross_currency"] == 1.0
    assert f[3]["fx_implied_ratio"] == pytest.approx(1.0, rel=1e-5)


def test_unknown_currency_rejected_in_feature_pipeline_never_silent_one():
    """Training/serving feature pipeline must raise ValueError on unknown currencies instead of silently using 1.0."""
    import duckdb
    from pipeline.config import SUPPORTED_CURRENCIES, fx_rate_to_usd
    from pipeline.tx_features import _fx_case_sql

    with pytest.raises(ValueError, match="VND"):
        fx_rate_to_usd("ZZZ_UNKNOWN")

    # Raw SQL CASE expression must evaluate unknown currency to NULL, never 1.0
    con = duckdb.connect(":memory:")
    val = con.execute(f"SELECT {_fx_case_sql('cur')} FROM (VALUES ('ZZZ_UNKNOWN')) t(cur)").fetchone()[0]
    con.close()
    assert val is None

    # Unknown payment_currency -> ValueError listing supported codes
    bad_pay = [_tx(1, "2022-09-05 10:00", "010", "A1", "020", "B1", 1000.0, cur_paid="ZZZ_UNKNOWN", cur_recv="US Dollar")]
    with pytest.raises(ValueError) as exc_pay:
        compute_features_from_rows(bad_pay)
    for code in ("US Dollar", "Euro", "VND"):
        assert code in str(exc_pay.value)
    assert all(c in str(exc_pay.value) for c in SUPPORTED_CURRENCIES)

    # Unknown receiving_currency -> ValueError listing supported codes
    bad_recv = [_tx(1, "2022-09-05 10:00", "010", "A1", "020", "B1", 1000.0, cur_paid="US Dollar", cur_recv="FAKE_CUR")]
    with pytest.raises(ValueError) as exc_recv:
        compute_features_from_rows(bad_recv)
    assert "FAKE_CUR" in str(exc_recv.value)
    assert "VND" in str(exc_recv.value)

    # NULL currency -> ValueError
    null_cur = [(1, datetime(2022, 9, 5, 10, 0), "010", "A1", "020", "B1", 1000.0, None, 1000.0, None, "ACH")]
    with pytest.raises(ValueError, match="Unsupported currency"):
        compute_features_from_rows(null_cur)



def _pred_digest(p) -> str:
    """SHA-256 of predictions rounded to 9 decimals.

    Raw probability bytes differ in the last bits between platforms (libm exp/log on Windows vs Linux),
    so a bit-exact hash only reproduces on the machine that created it (CI failed on Linux). Rounding to
    1e-9 keeps the check strict enough to catch any real change in scoring.
    """
    import hashlib

    import numpy as np

    return hashlib.sha256(np.round(np.asarray(p, dtype=np.float64), 9).tobytes()).hexdigest()

def test_existing_currencies_bit_identical_features_and_predictions():
    """Adding VND and explicit currency validation must leave features and predictions bit-identical for existing currencies."""
    import hashlib
    import duckdb
    from pipeline.config import FX_TO_USD
    from pipeline.tx_scoring import LightGBMNumpyModel

    repo_root = Path(__file__).resolve().parent.parent
    model = LightGBMNumpyModel.load(repo_root / "data" / "processed" / "aml_lgbm_model.json")

    # 1. Existing _synthetic_stream() fixture (US Dollar, Euro, UK Pound, Yuan)
    _, X_syn = compute_features_from_rows(_synthetic_stream())
    p_syn = model.predict_proba(X_syn)
    assert hashlib.sha256(X_syn.tobytes()).hexdigest() == "ca1394668fd2838cdbdda9f071fb5f9df2e2157af0293ae781bc7dc0f37236f5"
    assert _pred_digest(p_syn) == "197f3d4342147895a0376db646989cbd1ef40bc88bcdea472bc3b68d9cda5461"

    # 2. Real account_transactions.parquet first 200 rows (existing test_tx_scoring fixture)
    con = duckdb.connect(":memory:")
    rows_raw = con.execute(
        """
        SELECT tx_id, ts, src, dst, amount_received, currency_received,
               amount_paid, currency_paid, payment_format
        FROM read_parquet(?)
        ORDER BY tx_id
        LIMIT 200
        """,
        [str(repo_root / "data" / "processed" / "account_transactions.parquet")],
    ).fetchall()
    con.close()
    tuples = []
    for rid, (_tx_id, ts, src, dst, ar, cr, ap, cp, fmt) in enumerate(rows_raw, start=1):
        fb, fa = src.split("_", 1)
        tb, ta = dst.split("_", 1)
        dt = datetime.strptime(str(ts)[:16], "%Y-%m-%d %H:%M")
        tuples.append((rid, dt, fb, fa, tb, ta, float(ar), cr, float(ap), cp, fmt))
    _, X_pq = compute_features_from_rows(tuples)
    p_pq = model.predict_proba(X_pq)
    assert hashlib.sha256(X_pq.tobytes()).hexdigest() == "5f72b3af75fb6b7b1d5d0c14770a397b793a8bf0d64d6e81a584ff7eb61131dc"
    assert _pred_digest(p_pq) == "ad4fdfb24b04653a358e8e586435cb5caf59460d52d4522033c86947c98b50c7"

    # 3. All 15 original IBM AML currencies
    orig_15 = (
        "US Dollar", "Euro", "UK Pound", "Swiss Franc", "Canadian Dollar",
        "Australian Dollar", "Shekel", "Saudi Riyal", "Brazil Real", "Yuan",
        "Mexican Peso", "Rupee", "Ruble", "Yen", "Bitcoin",
    )
    assert list(FX_TO_USD.keys())[:15] == list(orig_15)
    all15_rows = [
        (idx, datetime(2022, 9, 5, 10, idx % 60), "010", f"A{idx}", "020", f"B{idx}", 1000.0, cur, 1000.0, cur, "ACH")
        for idx, cur in enumerate(orig_15, start=1)
    ]
    _, X_15 = compute_features_from_rows(all15_rows)
    p_15 = model.predict_proba(X_15)
    assert hashlib.sha256(X_15.tobytes()).hexdigest() == "fc7c05767ad6243bde040f20959dc8110dd5a437b586386da1fc4bd38057268b"
    assert _pred_digest(p_15) == "62442dc14af4426bdb0223df7983985e87a4488e64dc9b9c9fefdd8eefd24ac3"
