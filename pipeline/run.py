"""Run the batch pipeline: clean -> detect cycles -> export small analytical tables.

    python -m pipeline.run --transactions data/raw/HI-Small_Trans.csv \
        --accounts data/raw/HI-Small_accounts.csv --patterns data/raw/HI-Small_Patterns.txt

Spark does the heavy lifting (5M rows, multi-step self-joins). Outputs are small Parquet/JSON files
that the API serves through DuckDB; the marts step (pipeline.marts) then builds cycle-level tables.
"""
import argparse
import json
import os
import platform
import time

from pyspark.sql import Window, functions as F

from .clean import clean, orphan_accounts, read_raw
from .config import Config
from .cycles import find_cycles, to_long
from .patterns import read_patterns
from .spark import get_spark


def parse_args() -> Config:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--transactions", required=True)
    p.add_argument("--accounts", required=True)
    p.add_argument("--patterns", default=None)
    p.add_argument("--out-dir", default="data/processed")
    p.add_argument("--max-window-hours", type=int, default=72)
    p.add_argument("--hub-threshold", type=int, default=1000)
    p.add_argument("--shuffle-partitions", type=int, default=16)
    p.add_argument("--driver-memory", default="8g")
    a = p.parse_args()
    return Config(transactions=a.transactions, accounts=a.accounts, patterns=a.patterns,
                  out_dir=a.out_dir, max_window_hours=a.max_window_hours, hub_threshold=a.hub_threshold,
                  shuffle_partitions=a.shuffle_partitions, driver_memory=a.driver_memory)


def write(df_pd, out_dir, name):
    path = os.path.join(out_dir, name)
    df_pd.to_parquet(path, index=False, compression="zstd")
    print(f"    wrote {name}: {len(df_pd):,} rows, {os.path.getsize(path) / 1e6:.2f} MB")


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

    # 3. Labelled patterns (only used for evaluation) -----------------------------------------
    if cfg.patterns:
        pat = read_patterns(spark, cfg.patterns)
        pat_pd = pat.join(edges.select("tx_id", "ts"), "tx_id", "left") \
                    .withColumn("in_clean_data", F.col("ts").isNotNull()).drop("ts").toPandas()
        write(pat_pd, cfg.out_dir, "patterns.parquet")
    lap("patterns")

    # 4. Baseline: rank single transactions by amount within currency (no network information)
    budget = int(ce["tx_id"].nunique() * 1.5) + 100
    w_amt = Window.partitionBy("currency_paid").orderBy(F.col("amount_paid").desc())
    base = (edges.withColumn("pct_rank", F.percent_rank().over(w_amt))
                 .orderBy("pct_rank", "tx_id").limit(budget)
                 .select("tx_id", "label").toPandas())
    base.insert(0, "rank", range(1, len(base) + 1))
    write(base, cfg.out_dir, "baseline_rank.parquet")
    lap("baseline")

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

    span = edges.agg(F.min("ts").alias("a"), F.max("ts").alias("b")).first()
    meta = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "dataset": "IBM Transactions for Anti Money Laundering - HI-Small (synthetic)",
        "params": {"window_hours": cfg.window_hours, "max_window_hours": cfg.max_window_hours,
                   "hub_threshold": cfg.hub_threshold, "hops": [2, 3], "dev_day": cfg.dev_day},
        "raw_rows": funnel[0]["rows"], "clean_rows": N, "clean_laundering": N_LAUNDERING,
        "accounts_in_clean_data": deg.count(),
        "time_range": [str(span["a"]), str(span["b"])],
        "funnel": funnel, "checks": checks, "orphan_accounts": n_orphans,
        "hubs": hubs, "cycle_search": counts,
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
