"""Parity tests between the DuckDB detectors (aml_detection) and the Spark research pipeline
(pipeline/cycles.py and pipeline/typologies.py).

Documented Spark rules used to derive the expected detections on PARITY_FIXTURE:
  1. pipeline/cycles.py :: find_cycles(edges, window_hours=24)
     - Step 1 -> Step 2 join: dst1 == src2, ts1 <= ts2 <= ts1 + 24h, tx_id1 != tx_id2.
     - 2-hop cycles: dst2 == src1; deduplicated by sorted [tx_id1, tx_id2].
     - 3-hop cycles: open 2-hop (dst2 != src1) joined to Step 3 with dst2 == src3, dst3 == src1,
       ts2 <= ts3 <= ts2 + 24h, tx_id3 not in {tx_id1, tx_id2}; deduplicated by sorted [tx_id1, tx_id2, tx_id3].
     - Expected cycles on PARITY_FIXTURE at window_hours=24:
         * 2-hop: ("101", "102")   [A -> B at 00:00, B -> A at 05:00; gap = 5h <= 24h]
         * 2-hop: ("103", "104")   [B1 -> B2 at 00:00, B2 -> B1 at +24:00; gap = 24h <= 24h]
         * 3-hop: ("107", "108", "109") [C -> D 00:00, D -> E 10:00, E -> C 20:00; max gap = 10h <= 24h]
         * Excluded:
             - ("105", "106"): F -> G 00:00, G -> F +30:00 (gap = 30h > 24h)
             - ("110", "111", "112"): P -> Q 05:00, Q -> R 01:00, R -> P 06:00 (no valid time-ordered rotation)
             - ("113", "114"): J -> K 00:00, K -> L 01:00 (open path, no return to J)

  2. pipeline/typologies.py :: detect_typologies(edges, fan_out_min_peers=5, pass_through_min_in=3, pass_through_min_out=2)
     - Filters to payment_format == "ACH" only.
     - Groups by (account, day) where day = date_format(ts, "yyyy-MM-dd").
     - Converts amount_paid to USD via pipeline.config.FX_TO_USD.
     - FAN_OUT: countDistinct(dst) >= 5.
     - PASS_THROUGH: countDistinct(src) >= 3 AND countDistinct(dst) >= 2 on the same day.
     - Expected typology alerts on PARITY_FIXTURE:
         * ("FAN_OUT", "FO1", "2022-09-05"):
             out_peers=5, tx_count=5, tx_ids={"201","202","203","204","205"},
             amount_usd = 5 * 1000.0 * FX_TO_USD["US Dollar"] = 5000.00
         * ("PASS_THROUGH", "MULE", "2022-09-05"):
             in_peers=3, out_peers=2, tx_count=5, tx_ids={"301","302","303","304","305"},
             amount_usd = 3 * 1000.0 * FX_TO_USD["Euro"] + 2 * 25959000.0 * FX_TO_USD["VND"]
                        = 3515.40 + 2000.00 = 5515.40
         * ("FAN_OUT", "COMBO", "2022-09-05"):
             out_peers=5, tx_count=5, tx_ids={"404","405","406","407","408"},
             amount_usd = 5 * 500.0 = 2500.00
         * ("PASS_THROUGH", "COMBO", "2022-09-05"):
             in_peers=3, out_peers=5, tx_count=8, tx_ids={"401".."408"},
             amount_usd = 3 * 1000.0 + 5 * 500.0 = 5500.00
         * Excluded:
             - "NORM": 5 recipients via Cheque (non-ACH)
             - "FO_LOW": 4 distinct ACH recipients (5 tx total, repeating one recipient)
"""
from __future__ import annotations

import datetime as dt
import shutil

import pytest

from aml_detection import DetectionConfig, detect_all
from pipeline.config import FX_TO_USD

T0 = dt.datetime(2022, 9, 5, 0, 0)


def _edge(
    tx_id: int,
    src: str,
    dst: str,
    ts: dt.datetime,
    amt: float = 100.0,
    cur: str = "US Dollar",
    fmt: str = "ACH",
) -> dict:
    return {
        "tx_id": tx_id,
        "src": src,
        "dst": dst,
        "ts": ts,
        "amount_paid": amt,
        "currency_paid": cur,
        "amount_received": amt,
        "currency_received": cur,
        "payment_format": fmt,
        "label": 0,
    }


PARITY_FIXTURE: list[dict] = [
    # --- Cycles ---
    # 2-hop within 24h (gap 5h) -> EXPECTED
    _edge(101, "A", "B", T0 + dt.timedelta(hours=0), 250.0, "US Dollar", "Wire"),
    _edge(102, "B", "A", T0 + dt.timedelta(hours=5), 250.0, "US Dollar", "Wire"),
    # 2-hop at exact 24h boundary -> EXPECTED
    _edge(103, "B1", "B2", T0 + dt.timedelta(hours=0), 100.0, "US Dollar", "Wire"),
    _edge(104, "B2", "B1", T0 + dt.timedelta(hours=24), 100.0, "US Dollar", "Wire"),
    # 2-hop over 24h (gap 30h) -> EXCLUDED at 24h
    _edge(105, "F", "G", T0 + dt.timedelta(hours=0), 100.0, "US Dollar", "Wire"),
    _edge(106, "G", "F", T0 + dt.timedelta(hours=30), 100.0, "US Dollar", "Wire"),
    # 3-hop within 24h per step -> EXPECTED
    _edge(107, "C", "D", T0 + dt.timedelta(hours=0), 400.0, "Euro", "Wire"),
    _edge(108, "D", "E", T0 + dt.timedelta(hours=10), 400.0, "Euro", "Wire"),
    _edge(109, "E", "C", T0 + dt.timedelta(hours=20), 400.0, "Euro", "Wire"),
    # Out-of-order 3-node loop -> EXCLUDED
    _edge(110, "P", "Q", T0 + dt.timedelta(hours=5), 100.0, "US Dollar", "Wire"),
    _edge(111, "Q", "R", T0 + dt.timedelta(hours=1), 100.0, "US Dollar", "Wire"),
    _edge(112, "R", "P", T0 + dt.timedelta(hours=6), 100.0, "US Dollar", "Wire"),
    # Open path -> EXCLUDED
    _edge(113, "J", "K", T0 + dt.timedelta(hours=0), 100.0, "US Dollar", "Wire"),
    _edge(114, "K", "L", T0 + dt.timedelta(hours=1), 100.0, "US Dollar", "Wire"),
    # --- Fan-Out ---
    # FO1: 5 distinct ACH recipients on 2022-09-05 -> EXPECTED FAN_OUT
    *[_edge(201 + i, "FO1", f"R{i}", T0 + dt.timedelta(hours=8, minutes=10 * i), 1000.0, "US Dollar", "ACH") for i in range(5)],
    # NORM: 5 distinct Cheque recipients -> EXCLUDED (non-ACH)
    *[_edge(211 + i, "NORM", f"N{i}", T0 + dt.timedelta(hours=9, minutes=5 * i), 100.0, "US Dollar", "Cheque") for i in range(5)],
    # FO_LOW: 4 distinct ACH recipients (5 tx total) -> EXCLUDED
    *[_edge(221 + i, "FO_LOW", f"L{i}", T0 + dt.timedelta(hours=9, minutes=i), 100.0, "US Dollar", "ACH") for i in range(4)],
    _edge(225, "FO_LOW", "L0", T0 + dt.timedelta(hours=9, minutes=10), 100.0, "US Dollar", "ACH"),
    # --- Pass-Through (multi-currency: Euro + VND) ---
    *[_edge(301 + i, f"S{i}", "MULE", T0 + dt.timedelta(hours=10, minutes=15 * i), 1000.0, "Euro", "ACH") for i in range(3)],
    *[_edge(304 + i, "MULE", f"D{i}", T0 + dt.timedelta(hours=11, minutes=15 * i), 25959000.0, "VND", "ACH") for i in range(2)],
    # --- Combined FAN_OUT + PASS_THROUGH ---
    *[_edge(401 + i, f"CS{i}", "COMBO", T0 + dt.timedelta(hours=12, minutes=i), 1000.0, "US Dollar", "ACH") for i in range(3)],
    *[_edge(404 + i, "COMBO", f"CD{i}", T0 + dt.timedelta(hours=13, minutes=i), 500.0, "US Dollar", "ACH") for i in range(5)],
]

EXPECTED_CYCLE_KEYS = {
    (2, ("101", "102")),
    (2, ("103", "104")),
    (3, ("107", "108", "109")),
}

EXPECTED_TYPOLOGY_ALERTS = {
    ("FAN_OUT", "FO1", "2022-09-05"): {
        "in_peers": 0,
        "out_peers": 5,
        "tx_count": 5,
        "amount_usd": 5000.0,
        "tx_ids": {"201", "202", "203", "204", "205"},
    },
    ("PASS_THROUGH", "MULE", "2022-09-05"): {
        "in_peers": 3,
        "out_peers": 2,
        "tx_count": 5,
        "amount_usd": round(3 * 1000.0 * FX_TO_USD["Euro"] + 2 * 25959000.0 * FX_TO_USD["VND"], 2),
        "tx_ids": {"301", "302", "303", "304", "305"},
    },
    ("FAN_OUT", "COMBO", "2022-09-05"): {
        "in_peers": 0,
        "out_peers": 5,
        "tx_count": 5,
        "amount_usd": 2500.0,
        "tx_ids": {"404", "405", "406", "407", "408"},
    },
    ("PASS_THROUGH", "COMBO", "2022-09-05"): {
        "in_peers": 3,
        "out_peers": 5,
        "tx_count": 8,
        "amount_usd": 5500.0,
        "tx_ids": {"401", "402", "403", "404", "405", "406", "407", "408"},
    },
}


def _duckdb_summary() -> tuple[set[tuple[int, tuple[str, ...]]], dict[tuple[str, str, str], dict]]:
    cfg = DetectionConfig(
        window_hours=24,
        fan_out_min_peers=5,
        pass_through_min_in=3,
        pass_through_min_out=2,
        hub_threshold=1000,
    )
    res = detect_all(PARITY_FIXTURE, cfg)
    cycles = {(c.hops, tuple(sorted(c.cycle_key))) for c in res.cycles}
    typologies: dict[tuple[str, str, str], dict] = {}
    for fo in res.fan_out:
        typologies[("FAN_OUT", fo.account, fo.day)] = {
            "in_peers": 0,
            "out_peers": fo.out_peers,
            "tx_count": fo.tx_count,
            "amount_usd": fo.amount_usd,
            "tx_ids": set(fo.tx_ids),
        }
    for pt in res.pass_through:
        typologies[("PASS_THROUGH", pt.account, pt.day)] = {
            "in_peers": pt.in_peers,
            "out_peers": pt.out_peers,
            "tx_count": pt.tx_count,
            "amount_usd": pt.amount_usd,
            "tx_ids": set(pt.tx_ids),
        }
    return cycles, typologies


def test_duckdb_matches_documented_spark_expectations():
    """Always runs without Java/Spark: verifies DuckDB against Spark-derived expectations."""
    cycles, typologies = _duckdb_summary()
    assert cycles == EXPECTED_CYCLE_KEYS
    assert typologies == EXPECTED_TYPOLOGY_ALERTS


def _has_java_and_pyspark() -> bool:
    if shutil.which("java") is None:
        return False
    try:
        import pyspark  # noqa: F401
        import pandas  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.mark.skipif(not _has_java_and_pyspark(), reason="Java or PySpark is not available")
def test_duckdb_matches_live_spark_detectors():
    """Runs both Spark (pipeline/cycles.py + pipeline/typologies.py) and DuckDB on PARITY_FIXTURE."""
    import pandas as pd

    from pipeline.cycles import find_cycles
    from pipeline.spark import get_spark
    from pipeline.typologies import detect_typologies as spark_detect_typologies

    duck_cycles, duck_typologies = _duckdb_summary()

    spark = get_spark(driver_memory="1g", shuffle_partitions=2)
    try:
        pdf = pd.DataFrame(PARITY_FIXTURE)
        edges = spark.createDataFrame(pdf).cache()

        c2, c3, _ = find_cycles(edges, 24)
        spark_cycles = {
            (2, tuple(sorted(str(x) for x in r["cycle_key"]))) for r in c2.select("cycle_key").collect()
        } | {
            (3, tuple(sorted(str(x) for x in r["cycle_key"]))) for r in c3.select("cycle_key").collect()
        }

        alerts_df, flagged_tx_df = spark_detect_typologies(
            edges,
            fan_out_min_peers=5,
            pass_through_min_in=3,
            pass_through_min_out=2,
        )
        spark_typologies: dict[tuple[str, str, str], dict] = {}
        for r in alerts_df.collect():
            spark_typologies[(r["typology"], r["account"], r["day"])] = {
                "in_peers": int(r["in_peers"]),
                "out_peers": int(r["out_peers"]),
                "tx_count": int(r["tx_count"]),
                "amount_usd": round(float(r["amount_usd"]), 2),
            }
        spark_flagged_tx = {(r["typology"], str(r["tx_id"])) for r in flagged_tx_df.collect()}
    finally:
        spark.stop()

    assert duck_cycles == spark_cycles == EXPECTED_CYCLE_KEYS
    assert set(duck_typologies) == set(spark_typologies) == set(EXPECTED_TYPOLOGY_ALERTS)
    for key, spark_vals in spark_typologies.items():
        for field in ("in_peers", "out_peers", "tx_count", "amount_usd"):
            assert duck_typologies[key][field] == spark_vals[field], (key, field)

    duck_flagged_tx = {
        (typ, tx_id) for (typ, _acc, _day), vals in duck_typologies.items() for tx_id in vals["tx_ids"]
    }
    assert duck_flagged_tx == spark_flagged_tx


@pytest.mark.skipif(not _has_java_and_pyspark(), reason="Java or PySpark is not available")
def test_half_cent_usd_rounding_matches_spark_f_round():
    """DuckDB detectors round USD like Spark's F.round(col, 2) (HALF_UP), not Python's half-even round()."""
    from pyspark.sql import functions as F

    from aml_detection.detectors import _usd
    from pipeline.spark import get_spark

    values = [0.125, 1.005, 2.675, 0.5 + 2.175, 1234.565, 0.015, -2.675, 1000.0, 3515.4]
    spark = get_spark(driver_memory="1g", shuffle_partitions=2)
    try:
        df = spark.createDataFrame([(i, v) for i, v in enumerate(values)], "i int, v double")
        spark_rounded = {r["i"]: r["r"] for r in df.select("i", F.round("v", 2).alias("r")).collect()}
    finally:
        spark.stop()
    assert [_usd(v) for v in values] == [spark_rounded[i] for i in range(len(values))]
