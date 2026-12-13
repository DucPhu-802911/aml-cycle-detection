"""Spark tests for batch ingestion currency validation and typology USD conversion."""
from __future__ import annotations

from datetime import datetime

import pytest

pytest.importorskip("pyspark")
from pyspark.sql import types as T

from pipeline.clean import clean
from pipeline.config import RAW_COLUMNS, SUPPORTED_CURRENCIES, convert_to_usd
from pipeline.spark import get_spark
from pipeline.typologies import _usd_expr, detect_typologies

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

EDGE_SCHEMA = T.StructType([
    T.StructField("tx_id", T.LongType(), False),
    T.StructField("src", T.StringType(), False),
    T.StructField("dst", T.StringType(), False),
    T.StructField("ts", T.TimestampType(), False),
    T.StructField("amount_paid", T.DoubleType(), False),
    T.StructField("currency_paid", T.StringType(), True),
    T.StructField("amount_received", T.DoubleType(), False),
    T.StructField("currency_received", T.StringType(), True),
    T.StructField("payment_format", T.StringType(), False),
    T.StructField("label", T.IntegerType(), False),
])

RAW_SCHEMA = T.StructType(
    [T.StructField(c, T.StringType(), True) for c in RAW_COLUMNS]
    + [T.StructField("tx_id", T.LongType(), False)]
)


@pytest.fixture(scope="module")
def spark():
    s = get_spark(driver_memory="1g", shuffle_partitions=2)
    yield s
    s.stop()


def _raw_row(tx_id: int, cur_paid: str | None, cur_recv: str | None, amt: str = "1000.0"):
    return (
        "2022/09/05 08:00",
        "010",
        f"A{tx_id}",
        "020",
        f"B{tx_id}",
        amt,
        cur_recv,
        amt,
        cur_paid,
        "ACH",
        "0",
        tx_id,
    )


def _edge_row(
    tx_id: int,
    src: str,
    dst: str,
    ts_str: str,
    amt: float,
    cur_paid: str | None,
    cur_recv: str | None = "US Dollar",
    fmt: str = "ACH",
    label: int = 0,
):
    return (
        tx_id,
        src,
        dst,
        datetime.strptime(ts_str, "%Y-%m-%d %H:%M"),
        float(amt),
        cur_paid,
        float(amt),
        cur_recv,
        fmt,
        label,
    )


def test_batch_ingestion_rejects_unknown_and_null_currencies_with_counts(spark):
    """clean() must validate Payment Currency and Receiving Currency once at ingestion, listing bad values and counts."""
    bad_rows = [
        _raw_row(1, "ZZZ_UNKNOWN", "US Dollar", "1000000.0"),
        _raw_row(2, "ZZZ_UNKNOWN", "FAKE_RECV", "500.0"),
        _raw_row(3, None, "US Dollar", "200.0"),
        _raw_row(4, "US Dollar", None, "300.0"),
        _raw_row(5, "VND", "VND", "1000000.0"),
    ]
    raw_df = spark.createDataFrame(bad_rows, RAW_SCHEMA)

    with pytest.raises(ValueError) as exc_info:
        clean(raw_df, hub_threshold=1000)

    msg = str(exc_info.value)
    assert "ZZZ_UNKNOWN" in msg
    assert "FAKE_RECV" in msg
    assert "NULL" in msg
    assert "(2)" in msg
    assert "(1)" in msg
    for cur in ("US Dollar", "VND"):
        assert cur in msg


def test_typologies_unknown_and_null_currency_raises(spark):
    """detect_typologies() must raise on unknown/NULL currencies and _usd_expr must never fall back to 1.0."""
    # Direct _usd_expr check: unknown currency evaluates to NULL, never 1.0
    probe = spark.createDataFrame(
        [(1_000_000.0, "ZZZ_UNKNOWN")],
        T.StructType([
            T.StructField("amount_paid", T.DoubleType(), False),
            T.StructField("currency_paid", T.StringType(), True),
        ]),
    )
    val = probe.select(_usd_expr("amount_paid", "currency_paid").alias("amount_usd")).first()["amount_usd"]
    assert val is None

    # Unknown payment currency in FAN_OUT rows -> raises ValueError instead of becoming 1,000,000 USD
    bad_edges = spark.createDataFrame(
        [
            _edge_row(i, "1_FO", f"2_R{i}", f"2022-09-05 08:{i:02d}", 1_000_000.0, "ZZZ_UNKNOWN", "US Dollar")
            for i in range(1, 6)
        ],
        EDGE_SCHEMA,
    )
    with pytest.raises(ValueError) as exc_info:
        detect_typologies(bad_edges, fan_out_min_peers=5, pass_through_min_in=3, pass_through_min_out=2)
    msg = str(exc_info.value)
    assert "ZZZ_UNKNOWN" in msg
    assert "(5)" in msg

    # NULL receiving currency -> raises ValueError
    null_edges = spark.createDataFrame(
        [
            _edge_row(i, "1_FO", f"2_R{i}", f"2022-09-05 08:{i:02d}", 100.0, "US Dollar", None)
            for i in range(1, 6)
        ],
        EDGE_SCHEMA,
    )
    with pytest.raises(ValueError) as exc_null:
        detect_typologies(null_edges, fan_out_min_peers=5, pass_through_min_in=3, pass_through_min_out=2)
    assert "NULL" in str(exc_null.value)


def test_clean_and_typologies_all_15_original_currencies_and_vnd_exact(spark):
    """All 15 original currencies + VND must pass clean() and convert identically to config.convert_to_usd."""
    all_currencies = ORIG_15_CURRENCIES + ("VND",)
    assert SUPPORTED_CURRENCIES == all_currencies

    # 1. clean() accepts all 15 original currencies + VND
    raw_rows = [
        _raw_row(idx + 1, cur, cur, "1000000.0" if cur == "VND" else str(1000.0 + idx * 10.0))
        for idx, cur in enumerate(all_currencies)
    ]
    edges_clean, _, checks, _ = clean(spark.createDataFrame(raw_rows, RAW_SCHEMA), hub_threshold=1000)
    assert edges_clean.count() == len(all_currencies)
    assert all(checks.values())
    edges_clean.unpersist()

    # 2. detect_typologies() converts all 15 original currencies + VND identically to convert_to_usd
    edge_rows = []
    expected_by_tx: dict[int, float] = {}
    for idx, cur in enumerate(all_currencies, start=1):
        amt = 1_000_000.0 if cur == "VND" else 1_000.0 + idx * 10.0
        expected_by_tx[idx] = convert_to_usd(amt, cur)
        edge_rows.append(
            _edge_row(idx, "1_FO_ALL", f"2_R{idx:02d}", f"2022-09-05 08:{idx:02d}", amt, cur, cur, "ACH", 1)
        )

    edges_df = spark.createDataFrame(edge_rows, EDGE_SCHEMA)
    alerts_df, flagged_tx_df = detect_typologies(
        edges_df, fan_out_min_peers=5, pass_through_min_in=3, pass_through_min_out=2
    )

    flagged = {r["tx_id"]: r["amount_usd"] for r in flagged_tx_df.collect()}
    assert set(flagged.keys()) == set(expected_by_tx.keys())
    for tx_id, expected_usd in expected_by_tx.items():
        assert flagged[tx_id] == pytest.approx(expected_usd, rel=1e-12, abs=0.0)

    alerts = alerts_df.collect()
    assert len(alerts) == 1
    assert alerts[0]["amount_usd"] == pytest.approx(round(sum(expected_by_tx.values()), 2), rel=0.0, abs=1e-6)


def test_run_main_end_to_end_summary_and_vnd_conversion(spark, tmp_path, monkeypatch):
    """pipeline.run.main() must build typology_summary and exports without NameError and convert VND accurately."""
    import json
    import pandas as pd
    from pipeline import run as run_mod
    from pipeline.config import Config

    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "out"
    raw_dir.mkdir()

    # Two-hop 24h cycle in VND (1,000,000 VND each leg) + one slow 48h cycle excluded from 24h summary
    tx_csv = raw_dir / "trans.csv"
    tx_csv.write_text(
        "\n".join([
            "Timestamp,From Bank,From Account,To Bank,To Account,Amount Received,Receiving Currency,Amount Paid,Payment Currency,Payment Format,Is Laundering",
            "2022/09/05 08:00,010,A1,020,B1,1000000.0,VND,1000000.0,VND,ACH,1",
            "2022/09/05 09:00,020,B1,010,A1,1000000.0,VND,1000000.0,VND,ACH,1",
            "2022/09/05 08:00,010,C1,020,D1,500.0,US Dollar,500.0,US Dollar,Cheque,0",
            "2022/09/07 08:00,020,D1,010,C1,500.0,US Dollar,500.0,US Dollar,Cheque,0",
        ]) + "\n",
        encoding="utf-8",
    )
    acc_csv = raw_dir / "accounts.csv"
    acc_csv.write_text(
        "\n".join([
            "Bank Name,Bank ID,Account Number,Entity ID,Entity Name",
            "Bank 10,010,A1,E1,Ent 1",
            "Bank 20,020,B1,E2,Ent 2",
            "Bank 10,010,C1,E3,Ent 3",
            "Bank 20,020,D1,E4,Ent 4",
        ]) + "\n",
        encoding="utf-8",
    )

    cfg = Config(
        transactions=str(tx_csv),
        accounts=str(acc_csv),
        patterns=None,
        out_dir=str(out_dir),
        max_window_hours=72,
        hub_threshold=1000,
        shuffle_partitions=2,
        driver_memory="1g",
    )

    class _KeepAliveSpark:
        def __getattr__(self, name):
            return getattr(spark, name)

        def stop(self):
            pass

    monkeypatch.setattr(run_mod, "parse_args", lambda: cfg)
    monkeypatch.setattr(run_mod, "get_spark", lambda **_: _KeepAliveSpark())

    run_mod.main()

    summary = pd.read_parquet(out_dir / "typology_summary.parquet").set_index("typology")
    assert int(summary.loc["ROUND_TRIP", "alerts"]) == 1
    assert int(summary.loc["COMBINED", "alerts"]) == 1
    assert int(summary.loc["ROUND_TRIP", "flagged_tx"]) == 2
    expected_usd = round(2 * convert_to_usd(1_000_000.0, "VND"), 2)
    assert float(summary.loc["ROUND_TRIP", "amount_usd_flagged"]) == pytest.approx(expected_usd, rel=0.0, abs=1e-6)
    assert float(summary.loc["ROUND_TRIP", "amount_usd_laundering"]) == pytest.approx(expected_usd, rel=0.0, abs=1e-6)

    meta = json.loads((out_dir / "pipeline_meta.json").read_text(encoding="utf-8"))
    assert meta["typology_counts"]["ROUND_TRIP"] == 1
    assert (out_dir / "accounts.parquet").exists()
    assert (out_dir / "account_transactions.parquet").exists()


def test_usd_expr_handles_quote_and_backslash_in_currency_name(spark, monkeypatch):
    """_usd_expr must use the Spark Column API so currencies with ' or \\ convert instead of returning NULL."""
    from pipeline import config

    quote_cur = "O'Coin"
    slash_cur = "Back\\Slash"
    both_cur = "Quote'And\\Slash"
    monkeypatch.setitem(config.FX_TO_USD, quote_cur, 1.5)
    monkeypatch.setitem(config.FX_TO_USD, slash_cur, 3.0)
    monkeypatch.setitem(config.FX_TO_USD, both_cur, 2.5)

    probe = spark.createDataFrame(
        [
            (100.0, quote_cur),
            (100.0, slash_cur),
            (100.0, both_cur),
            (100.0, "US Dollar"),
            (100.0, "ZZZ_UNKNOWN"),
        ],
        T.StructType([
            T.StructField("amount_paid", T.DoubleType(), False),
            T.StructField("currency_paid", T.StringType(), True),
        ]),
    )
    rows = {
        r["currency_paid"]: r["amount_usd"]
        for r in probe.select(
            "currency_paid",
            _usd_expr("amount_paid", "currency_paid").alias("amount_usd"),
        ).collect()
    }
    assert rows[quote_cur] == pytest.approx(150.0, rel=1e-12, abs=0.0)
    assert rows[slash_cur] == pytest.approx(300.0, rel=1e-12, abs=0.0)
    assert rows[both_cur] == pytest.approx(250.0, rel=1e-12, abs=0.0)
    assert rows["US Dollar"] == pytest.approx(100.0, rel=1e-12, abs=0.0)
    assert rows["ZZZ_UNKNOWN"] is None
