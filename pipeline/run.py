"""Run the batch pipeline: clean -> detect cycles & multi-typologies -> export small analytical tables.

    python -m pipeline.run --transactions data/raw/HI-Small_Trans.csv \
        --accounts data/raw/HI-Small_accounts.csv --patterns data/raw/HI-Small_Patterns.txt

Spark does the heavy lifting (5M rows, multi-step self-joins, multi-typology aggregations). Outputs
are small Parquet/JSON files that the API serves through DuckDB; the marts step (pipeline.marts or
dbt-duckdb) then builds cycle-level and typology analytical marts.
"""
import argparse
import json
import os
import platform
import time

import pandas as pd
from pyspark.sql import Window, functions as F

from .clean import clean, orphan_accounts, read_raw
from .config import (
    Config,
    RAW_DATA_DIR_ENV,
    SUPPORTED_CURRENCIES,
    convert_to_usd,
    format_currency_validation_error,
    raw_file_paths,
)
from .cycles import find_cycles, to_long
from .patterns import read_patterns
from .spark import get_spark
from .typologies import detect_typologies


def parse_args() -> Config:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--raw-dir", default=None, help=f"Directory with HI-Small raw files (default: ${RAW_DATA_DIR_ENV} or data/raw)")
    p.add_argument("--transactions", default=None)
    p.add_argument("--accounts", default=None)
    p.add_argument("--patterns", default=None)
    p.add_argument("--out-dir", default="data/processed")
    p.add_argument("--max-window-hours", type=int, default=72)
    p.add_argument("--hub-threshold", type=int, default=1000)
    p.add_argument("--shuffle-partitions", type=int, default=16)
    p.add_argument("--driver-memory", default="8g")
    a = p.parse_args()
    defaults = raw_file_paths(a.raw_dir)
    transactions = a.transactions or defaults["transactions"]
    accounts = a.accounts or defaults["accounts"]
    patterns = a.patterns if a.patterns is not None else (defaults["patterns"] if os.path.exists(defaults["patterns"]) else None)
    return Config(transactions=transactions, accounts=accounts, patterns=patterns,
                  out_dir=a.out_dir, max_window_hours=a.max_window_hours, hub_threshold=a.hub_threshold,
                  shuffle_partitions=a.shuffle_partitions, driver_memory=a.driver_memory)


def write(df_pd, out_dir, name):
    path = os.path.join(out_dir, name)
    df_pd.to_parquet(path, index=False, compression="zstd")
    print(f"    wrote {name}: {len(df_pd):,} rows, {os.path.getsize(path) / 1e6:.2f} MB")


def _validate_pandas_currencies(df: pd.DataFrame, cols: tuple[tuple[str, str], ...]) -> None:
    """Reject any NULL or unsupported currency values in a pandas DataFrame."""
    allowed = set(SUPPORTED_CURRENCIES)
    bad_entries: list[tuple[str, str | None, int]] = []
    for label, col in cols:
        if col not in df.columns:
            continue
        series = df[col]
        is_null = series.isna()
        null_cnt = int(is_null.sum())
        if null_cnt:
            bad_entries.append((label, None, null_cnt))
        non_null = series[~is_null]
        invalid = non_null[~non_null.isin(allowed)]
        if len(invalid):
            for val, cnt in invalid.value_counts().items():
                bad_entries.append((label, str(val), int(cnt)))
    if bad_entries:
        raise ValueError(format_currency_validation_error(bad_entries, "round-trip cycle edges"))


def round_trip_transactions(ce: pd.DataFrame, window_hours: int) -> tuple[pd.DataFrame, int]:
    """Extract deduplicated round-trip cycle transactions within window_hours and qualifying cycle count."""
    _validate_pandas_currencies(
        ce,
        (("payment_currency", "currency_paid"), ("receiving_currency", "currency_received")),
    )
    if len(ce) == 0:
        return pd.DataFrame(columns=["tx_id", "label", "amount_usd", "typology"]), 0
    ce_max_gap = ce.groupby("cycle_key")["gap_h"].max()
    c24_keys = set(ce_max_gap[ce_max_gap <= window_hours].index)
    rt_tx = (
        ce[ce["cycle_key"].isin(c24_keys)][["tx_id", "label", "amount_paid", "currency_paid"]]
        .drop_duplicates("tx_id")
        .copy()
    )
    rt_tx["amount_usd"] = [
        convert_to_usd(amt, cur)
        for amt, cur in zip(rt_tx["amount_paid"], rt_tx["currency_paid"])
    ]
    rt_tx = rt_tx[["tx_id", "label", "amount_usd"]]
    rt_tx["typology"] = "ROUND_TRIP"
    return rt_tx, len(c24_keys)


def main():
    cfg = parse_args()
    os.makedirs(cfg.out_dir, exist_ok=True)
    timings = {}
    t_all = t = time.time()

    def lap(name):
        nonlocal t
        now = time.time()
        timings[name] = round(now - t, 1)
        print(f"    [{name}] {timings[name]} s")
        t = now

    spark = get_spark(driver_memory=cfg.driver_memory, shuffle_partitions=cfg.shuffle_partitions)
    sc = spark.sparkContext
    print(f"Spark {spark.version} | master={sc.master} | cores={sc.defaultParallelism}")

    # 1. Ingest + clean -----------------------------------------------------------------------
    raw = read_raw(spark, cfg.transactions)
    edges, funnel, checks, hubs = clean(raw, cfg.hub_threshold)
    n_orphans = orphan_accounts(spark, edges, cfg.accounts)
    checks["no_orphan_accounts"] = n_orphans == 0
    for f in funnel:
        print(f"  {f['layer']:32s} {f['rows']:>10,d}  laundering {f['laundering']:>6,d}")
    print(f"  checks: {checks}")
    assert all(checks.values()), f"data-quality check failed: {checks}"
    lap("ingest_clean")

    N = funnel[-1]["rows"]
    N_LAUNDERING = funnel[-1]["laundering"]

    # 2. Cycles at the widest window ----------------------------------------------------------
    c2, c3, counts = find_cycles(edges, cfg.max_window_hours)
    print(f"  cycle search @ {cfg.max_window_hours}h: {counts}")
    lap("cycle_search")

    cycle_edges = to_long(c2, 2).unionByName(to_long(c3, 3))
    ce = cycle_edges.withColumn("ts", F.date_format("ts", "yyyy-MM-dd HH:mm")).toPandas()
    write(ce, cfg.out_dir, "cycle_edges.parquet")

    # 2b. Multi-typology detectors (Fan-Out & Pass-Through) -----------------------------------
    typ_alerts_df, typ_tx_df = detect_typologies(
        edges,
        fan_out_min_peers=cfg.fan_out_min_peers,
        pass_through_min_in=cfg.pass_through_min_in,
        pass_through_min_out=cfg.pass_through_min_out,
        validate_currency=False,
    )
    # Alert ids are numbered in this order, so it must not use the label: a low id would give the answer away.
    typ_alerts_pd = typ_alerts_df.orderBy(
        F.desc("tx_count"), F.desc("amount_usd"), "day", "typology", "account").toPandas()
    if len(typ_alerts_pd) > 0:
        typ_alerts_pd.insert(
            0,
            "alert_id",
            [
                f"{'FO' if t == 'FAN_OUT' else 'PT'}-{i:05d}"
                for i, t in enumerate(typ_alerts_pd["typology"], 1)
            ],
        )
    else:
        typ_alerts_pd.insert(0, "alert_id", pd.Series(dtype="str"))
    write(typ_alerts_pd, cfg.out_dir, "typology_alerts.parquet")

    typ_tx_pd = typ_tx_df.toPandas()
    lap("multi_typology")

    # 3. Labelled patterns (only used for evaluation) -----------------------------------------
    if cfg.patterns:
        pat = read_patterns(spark, cfg.patterns)
        pat_pd = pat.join(edges.select("tx_id", "ts"), "tx_id", "left") \
                    .withColumn("in_clean_data", F.col("ts").isNotNull()).drop("ts").toPandas()
        write(pat_pd, cfg.out_dir, "patterns.parquet")
    lap("patterns")

    # 4. Baseline: rank single transactions by amount within currency (no network information)
    # Budget covers combined multi-typology flagged transactions as well as cycles up to 72h
    all_flagged_budget = int(ce["tx_id"].nunique() + typ_tx_pd["tx_id"].nunique())
    budget = int(all_flagged_budget * 1.3) + 200
    w_amt = Window.partitionBy("currency_paid").orderBy(F.col("amount_paid").desc())
    base = (edges.withColumn("pct_rank", F.percent_rank().over(w_amt))
                 .orderBy("pct_rank", "tx_id").limit(budget)
                 .select("tx_id", "label").toPandas())
    base.insert(0, "rank", range(1, len(base) + 1))
    write(base, cfg.out_dir, "baseline_rank.parquet")
    lap("baseline")

    # 4b. Multi-typology transaction-level comparison (at default 24h cycle rule + Fan-Out + Pass-Through)
    rt_tx, n_round_trip = round_trip_transactions(ce, cfg.window_hours)

    all_typ_tx = pd.concat([rt_tx, typ_tx_pd], ignore_index=True)
    base_rate = N_LAUNDERING / N
    base_cum_tp = base.set_index("rank")["label"].cumsum()

    summary_rows = []
    for key, label_name, rule_desc, n_alerts in [
        ("ROUND_TRIP", "Round-trip cycles (2–3 hops, ≤ 24 h)", "Bounded self-join returning to origin within 24h/step", n_round_trip),
        ("FAN_OUT", f"Fan-out structuring (ACH ≥ {cfg.fan_out_min_peers} peers/day)", f"Single account sends ACH to ≥ {cfg.fan_out_min_peers} distinct recipients in 1 day", int((typ_alerts_pd["typology"] == "FAN_OUT").sum())),
        ("PASS_THROUGH", f"Gather-scatter mule (ACH ≥ {cfg.pass_through_min_in} in, ≥ {cfg.pass_through_min_out} out)", f"Account receives ACH from ≥ {cfg.pass_through_min_in} senders and sends to ≥ {cfg.pass_through_min_out} recipients same day", int((typ_alerts_pd["typology"] == "PASS_THROUGH").sum())),
        ("COMBINED", "Combined multi-typology ensemble", "Union of Round-trip + Fan-out + Gather-scatter (deduplicated by tx_id)", n_round_trip + len(typ_alerts_pd)),
    ]:
        sub = all_typ_tx if key == "COMBINED" else all_typ_tx[all_typ_tx["typology"] == key]
        sub = sub.drop_duplicates("tx_id")
        flagged = int(len(sub))
        tp = int(sub["label"].sum()) if flagged else 0
        prec = tp / flagged if flagged else 0.0
        rec = tp / N_LAUNDERING if N_LAUNDERING else 0.0
        lift = prec / base_rate if base_rate else 0.0
        usd_flagged = float(sub["amount_usd"].sum()) if flagged else 0.0
        usd_laund = float(sub.loc[sub["label"] == 1, "amount_usd"].sum()) if flagged else 0.0
        base_tp = int(base_cum_tp.get(flagged, base_cum_tp.iloc[-1])) if flagged else 0
        base_prec = base_tp / flagged if flagged else 0.0
        summary_rows.append({
            "typology": key,
            "name": label_name,
            "rule": rule_desc,
            "alerts": int(n_alerts),
            "flagged_tx": flagged,
            "true_pos": tp,
            "precision": round(prec, 6),
            "recall": round(rec, 6),
            "lift": round(lift, 2),
            "amount_usd_flagged": round(usd_flagged, 2),
            "amount_usd_laundering": round(usd_laund, 2),
            "baseline_precision": round(base_prec, 6),
            "vs_baseline": round(prec / base_prec, 2) if base_prec > 0 else None,
        })
    write(pd.DataFrame(summary_rows), cfg.out_dir, "typology_summary.parquet")

    # 5. Descriptive aggregates for the dashboard ---------------------------------------------
    daily = (edges.groupBy(F.date_format("ts", "yyyy-MM-dd").alias("day"))
                  .agg(F.count("*").alias("transactions"), F.sum("label").alias("laundering"))
                  .orderBy("day").toPandas())
    write(daily, cfg.out_dir, "daily.parquet")
    fmt = (edges.groupBy("payment_format")
                .agg(F.count("*").alias("transactions"), F.sum("label").alias("laundering"))
                .orderBy(F.desc("transactions")).toPandas())
    write(fmt, cfg.out_dir, "payment_formats.parquet")

    # 6. Account drill-down: every clean transaction touching an account that is in some cycle
    cyc_acc = cycle_edges.select(F.col("src").alias("acc")).distinct()
    acc_tx = (edges.join(F.broadcast(cyc_acc.withColumnRenamed("acc", "src")), "src", "left_semi")
                   .unionByName(edges.join(F.broadcast(cyc_acc.withColumnRenamed("acc", "dst")), "dst", "left_semi"))
                   .dropDuplicates(["tx_id"])
                   .withColumn("ts", F.date_format("ts", "yyyy-MM-dd HH:mm")))
    write(acc_tx.toPandas(), cfg.out_dir, "account_transactions.parquet")

    accounts = spark.read.csv(cfg.accounts, header=True).select(
        F.concat_ws("_", F.col("Bank ID").cast("long").cast("string"), F.col("Account Number")).alias("account"),
        F.col("Bank Name").alias("bank_name"), F.col("Entity ID").alias("entity_id"),
        F.col("Entity Name").alias("entity_name"))
    deg = (edges.select(F.col("src").alias("account"), F.lit(1).alias("o"), F.lit(0).alias("i"))
                .unionByName(edges.select(F.col("dst").alias("account"), F.lit(0).alias("o"), F.lit(1).alias("i")))
                .groupBy("account").agg(F.sum("o").alias("out_degree"), F.sum("i").alias("in_degree")))
    acc_pd = (accounts.join(F.broadcast(cyc_acc.withColumnRenamed("acc", "account")), "account", "left_semi")
                      .join(deg, "account", "left").toPandas())
    write(acc_pd, cfg.out_dir, "accounts.parquet")
    lap("export")

    span = edges.agg(
        F.date_format(F.min("ts"), "yyyy-MM-dd HH:mm:ss").alias("a"),
        F.date_format(F.max("ts"), "yyyy-MM-dd HH:mm:ss").alias("b"),
    ).first()
    meta = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "dataset": "IBM Transactions for Anti Money Laundering - HI-Small (synthetic)",
        "params": {
            "window_hours": cfg.window_hours, "max_window_hours": cfg.max_window_hours,
            "hub_threshold": cfg.hub_threshold, "hops": [2, 3], "dev_day": cfg.dev_day,
            "fan_out_min_peers": cfg.fan_out_min_peers,
            "pass_through_min_in": cfg.pass_through_min_in,
            "pass_through_min_out": cfg.pass_through_min_out,
        },
        "raw_rows": funnel[0]["rows"], "clean_rows": N, "clean_laundering": N_LAUNDERING,
        "accounts_in_clean_data": deg.count(),
        "time_range": [str(span["a"]), str(span["b"])],
        "funnel": funnel, "checks": checks, "orphan_accounts": n_orphans,
        "hubs": hubs, "cycle_search": counts,
        "typology_counts": {r["typology"]: r["alerts"] for r in summary_rows},
        "runtime": {"spark": spark.version, "cores": sc.defaultParallelism,
                    "driver_memory": cfg.driver_memory, "shuffle_partitions": cfg.shuffle_partitions,
                    "os": platform.platform(), "timings_s": timings,
                    "total_s": round(time.time() - t_all, 1)},
    }
    with open(os.path.join(cfg.out_dir, "pipeline_meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, default=str)
    print(f"TOTAL {meta['runtime']['total_s']} s")
    spark.stop()


if __name__ == "__main__":
    main()
