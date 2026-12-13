"""Multi-typology AML detectors in PySpark (Fan-Out & Gather-Scatter Pass-Through).

Both rules are label-free and calibrated strictly on the development day (2022-09-05):
  - FAN_OUT:      an account sends ACH transfers to >= 5 distinct recipients within a day.
  - PASS_THROUGH: an intermediary account receives ACH from >= 3 distinct senders AND disburses
                  ACH to >= 2 distinct recipients within the same day (mule / gather-scatter).
"""
from pyspark.sql import DataFrame, functions as F

from . import config
from .clean import validate_currencies


def _usd_expr(amt_col: str = "amount_paid", cur_col: str = "currency_paid"):
    rate_expr = None
    for cur, rate in config.FX_TO_USD.items():
        cond = F.col(cur_col) == F.lit(cur)
        rate_expr = (
            F.when(cond, F.lit(rate))
            if rate_expr is None
            else rate_expr.when(cond, F.lit(rate))
        )
    if rate_expr is None:
        rate_expr = F.lit(None).cast("double")
    else:
        rate_expr = rate_expr.otherwise(F.lit(None).cast("double"))
    return F.col(amt_col) * rate_expr.cast("double")


def detect_typologies(
    edges: DataFrame,
    fan_out_min_peers: int = 5,
    pass_through_min_in: int = 3,
    pass_through_min_out: int = 2,
    validate_currency: bool = True,
):
    """Run Fan-Out and Pass-Through detectors on clean edges.

    Returns (alerts_df, flagged_tx_df):
      - alerts_df: one row per detected (typology, account, day) alert
      - flagged_tx_df: distinct (typology, tx_id, label, amount_usd) for transaction-level metrics
    """
    if validate_currency:
        recv_col = "currency_received" if "currency_received" in edges.columns else None
        validate_currencies(
            edges,
            payment_col="currency_paid",
            receiving_col=recv_col,
            context="typology detection",
        )
    ach = (
        edges.filter(F.col("payment_format") == "ACH")
        .withColumn("day", F.date_format("ts", "yyyy-MM-dd"))
        .withColumn("amount_usd", _usd_expr("amount_paid", "currency_paid"))
        .cache()
    )

    out_agg = (
        ach.groupBy(F.col("src").alias("account"), "day")
        .agg(
            F.countDistinct("dst").alias("out_peers"),
            F.count("*").alias("out_tx"),
            F.sum("amount_usd").alias("out_usd"),
            F.sum("label").alias("out_laund"),
            F.min("ts").alias("out_start"),
            F.max("ts").alias("out_end"),
        )
    )
    in_agg = (
        ach.groupBy(F.col("dst").alias("account"), "day")
        .agg(
            F.countDistinct("src").alias("in_peers"),
            F.count("*").alias("in_tx"),
            F.sum("amount_usd").alias("in_usd"),
            F.sum("label").alias("in_laund"),
            F.min("ts").alias("in_start"),
            F.max("ts").alias("in_end"),
        )
    )

    # 1. FAN_OUT alerts
    fo_keys = out_agg.filter(F.col("out_peers") >= fan_out_min_peers).select(
        F.lit("FAN_OUT").alias("typology"),
        "account",
        "day",
        F.lit(0).cast("long").alias("in_peers"),
        F.col("out_peers").cast("long").alias("out_peers"),
        F.col("out_tx").cast("long").alias("tx_count"),
        F.round("out_usd", 2).alias("amount_usd"),
        F.date_format("out_start", "yyyy-MM-dd HH:mm").alias("start_ts"),
        F.date_format("out_end", "yyyy-MM-dd HH:mm").alias("end_ts"),
        F.col("out_laund").cast("long").alias("laundering_tx"),
    )

    fo_tx = (
        ach.join(
            fo_keys.select(F.col("account").alias("src"), "day"),
            ["src", "day"],
            "inner",
        )
        .select(F.lit("FAN_OUT").alias("typology"), "tx_id", "label", "amount_usd")
        .dropDuplicates(["typology", "tx_id"])
    )

    # 2. PASS_THROUGH (Gather-Scatter) alerts
    pt_joined = (
        in_agg.join(out_agg, ["account", "day"], "inner")
        .filter(
            (F.col("in_peers") >= pass_through_min_in)
            & (F.col("out_peers") >= pass_through_min_out)
        )
    )

    pt_keys = pt_joined.select(
        F.lit("PASS_THROUGH").alias("typology"),
        "account",
        "day",
        F.col("in_peers").cast("long").alias("in_peers"),
        F.col("out_peers").cast("long").alias("out_peers"),
        (F.col("in_tx") + F.col("out_tx")).cast("long").alias("tx_count"),
        F.round(F.col("in_usd") + F.col("out_usd"), 2).alias("amount_usd"),
        F.date_format(F.least("in_start", "out_start"), "yyyy-MM-dd HH:mm").alias("start_ts"),
        F.date_format(F.greatest("in_end", "out_end"), "yyyy-MM-dd HH:mm").alias("end_ts"),
        (F.col("in_laund") + F.col("out_laund")).cast("long").alias("laundering_tx"),
    )

    pt_key_pairs = pt_keys.select("account", "day")
    pt_tx = (
        ach.join(pt_key_pairs.withColumnRenamed("account", "src"), ["src", "day"], "inner")
        .select(F.lit("PASS_THROUGH").alias("typology"), "tx_id", "label", "amount_usd")
        .unionByName(
            ach.join(pt_key_pairs.withColumnRenamed("account", "dst"), ["dst", "day"], "inner")
            .select(F.lit("PASS_THROUGH").alias("typology"), "tx_id", "label", "amount_usd")
        )
        .dropDuplicates(["typology", "tx_id"])
    )

    alerts = (
        fo_keys.unionByName(pt_keys)
        .withColumn("is_laundering", F.col("laundering_tx") > 0)
        .withColumn("precision_tx", F.round(F.col("laundering_tx") / F.col("tx_count"), 4))
    )
    flagged_tx = fo_tx.unionByName(pt_tx)

    ach.unpersist()
    return alerts, flagged_tx
