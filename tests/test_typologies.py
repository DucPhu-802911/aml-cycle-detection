"""Unit tests for multi-typology PySpark detectors (Fan-Out & Gather-Scatter Pass-Through)."""
from datetime import datetime

import pytest

from pipeline.spark import get_spark
from pipeline.typologies import detect_typologies

COLS = [
    "tx_id", "src", "dst", "ts",
    "amount_paid", "currency_paid", "amount_received", "currency_received",
    "payment_format", "label",
]


@pytest.fixture(scope="module")
def spark():
    s = get_spark(driver_memory="1g", shuffle_partitions=2)
    yield s
    s.stop()


def _row(tx_id, src, dst, ts_str, amt=1000.0, fmt="ACH", label=0):
    return (tx_id, src, dst, datetime.strptime(ts_str, "%Y-%m-%d %H:%M"),
            amt, "US Dollar", amt, "US Dollar", fmt, label)


def test_fan_out_and_pass_through(spark):
    rows = [
        # Account FO1 sends ACH to 5 distinct recipients on 2022-09-05 -> triggers FAN_OUT
        _row(1, "1_FO1", "2_R1", "2022-09-05 08:00", 5000.0, "ACH", 1),
        _row(2, "1_FO1", "2_R2", "2022-09-05 08:10", 5000.0, "ACH", 1),
        _row(3, "1_FO1", "2_R3", "2022-09-05 08:20", 5000.0, "ACH", 1),
        _row(4, "1_FO1", "2_R4", "2022-09-05 08:30", 5000.0, "ACH", 1),
        _row(5, "1_FO1", "2_R5", "2022-09-05 08:40", 5000.0, "ACH", 1),
        # Account NORM sends Cheque (non-ACH) to 5 recipients -> should NOT trigger
        _row(11, "1_NORM", "2_N1", "2022-09-05 09:00", 100.0, "Cheque", 0),
        _row(12, "1_NORM", "2_N2", "2022-09-05 09:05", 100.0, "Cheque", 0),
        _row(13, "1_NORM", "2_N3", "2022-09-05 09:10", 100.0, "Cheque", 0),
        _row(14, "1_NORM", "2_N4", "2022-09-05 09:15", 100.0, "Cheque", 0),
        _row(15, "1_NORM", "2_N5", "2022-09-05 09:20", 100.0, "Cheque", 0),
        # Account MULE receives ACH from 3 senders and sends ACH to 2 recipients -> triggers PASS_THROUGH
        _row(21, "3_S1", "4_MULE", "2022-09-05 10:00", 2000.0, "ACH", 1),
        _row(22, "3_S2", "4_MULE", "2022-09-05 10:15", 2000.0, "ACH", 1),
        _row(23, "3_S3", "4_MULE", "2022-09-05 10:30", 2000.0, "ACH", 1),
        _row(24, "4_MULE", "5_D1", "2022-09-05 11:00", 2900.0, "ACH", 1),
        _row(25, "4_MULE", "5_D2", "2022-09-05 11:15", 2900.0, "ACH", 1),
    ]
    edges = spark.createDataFrame(rows, COLS)
    alerts_df, flagged_tx_df = detect_typologies(edges, fan_out_min_peers=5, pass_through_min_in=3, pass_through_min_out=2)

    alerts = { (r["typology"], r["account"]): r for r in alerts_df.collect() }
    assert ("FAN_OUT", "1_FO1") in alerts
    assert ("PASS_THROUGH", "4_MULE") in alerts
    assert len(alerts) == 2

    assert alerts[("FAN_OUT", "1_FO1")]["out_peers"] == 5
    assert alerts[("PASS_THROUGH", "4_MULE")]["in_peers"] == 3
    assert alerts[("PASS_THROUGH", "4_MULE")]["out_peers"] == 2
    assert alerts[("PASS_THROUGH", "4_MULE")]["tx_count"] == 5

    tx_ids = {r["tx_id"] for r in flagged_tx_df.collect()}
    assert tx_ids == {1, 2, 3, 4, 5, 21, 22, 23, 24, 25}
