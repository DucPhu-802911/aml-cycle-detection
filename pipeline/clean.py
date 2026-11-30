"""Ingestion and six-layer cleaning with a row-count reconciliation after every layer."""
from pyspark.sql import DataFrame, SparkSession, functions as F, types as T

from .config import RAW_COLUMNS


def read_raw(spark: SparkSession, path: str) -> DataFrame:
    """Read every column as string: keeps leading zeros of bank codes ('010') and lets the cleaning
    layers control type casting. The raw file has two columns both named 'Account', so an explicit
    schema is required to tell sender and receiver apart."""
    schema = T.StructType([T.StructField(c, T.StringType(), True) for c in RAW_COLUMNS])
    raw = spark.read.csv(path, header=True, schema=schema)
    # Deterministic transaction id: hash of the 11 raw fields (also used to match the patterns file)
    return raw.withColumn("tx_id", F.xxhash64(*[F.col(c) for c in RAW_COLUMNS]))


def account_id(bank_col: str, acc_col: str):
    """Account numbers repeat across banks, so the key is normalized bank code + account number."""
    return F.concat_ws("_", F.col(bank_col).cast("long").cast("string"), F.col(acc_col))


def clean(raw: DataFrame, hub_threshold: int):
    """Returns (edges, funnel, checks, hubs).

    edges  : one row per clean transaction (directed edge src -> dst), cached
    funnel : list of (layer, rows_after, laundering_rows_after)
    checks : dict of data-quality assertions (all must be True)
    hubs   : list of dropped hub accounts with their degree
    """
    funnel = []

    def log(name, df):
        r = df.agg(F.count("*").alias("n"), F.sum(F.col("Is Laundering").cast("int")).alias("l")).first()
        funnel.append({"layer": name, "rows": r["n"], "laundering": int(r["l"] or 0)})

    log("Raw CSV", raw)

    # L1: cast types, drop rows whose cast failed or whose required fields are missing
    l1 = (
        raw.withColumn("ts", F.to_timestamp("Timestamp", "yyyy/MM/dd HH:mm"))
        .withColumn("amount_paid", F.col("Amount Paid").cast("double"))
        .withColumn("amount_received", F.col("Amount Received").cast("double"))
        .withColumn("label", F.col("Is Laundering").cast("int"))
        .dropna(subset=["ts", "amount_paid", "amount_received", "label",
                        "From Bank", "From Account", "To Bank", "To Account"])
    )
    log("L1 Type casting", l1)

    # L2: normalize bank codes ('010' -> '10') and build account keys
    l2 = (
        l1.withColumn("src", account_id("From Bank", "From Account"))
        .withColumn("dst", account_id("To Bank", "To Account"))
        .dropna(subset=["src", "dst"])
    )
    log("L2 Bank code normalization", l2)

    # L3: exact duplicates (same 11 raw fields)
    l3 = l2.dropDuplicates(["tx_id"]).cache()
    log("L3 Exact duplicates", l3)

    # L4: amounts must be positive
    l4 = l3.filter((F.col("amount_paid") > 0) & (F.col("amount_received") > 0))
    log("L4 Non-positive amounts", l4)

    # L5: self-transfers cannot be part of a cycle between different accounts
    l5 = l4.filter(F.col("src") != F.col("dst"))
    log("L5 Self-transfers", l5)

    # L6: drop hub accounts (> threshold transactions): bounds the join fan-out
    deg = (
        l5.select(F.col("src").alias("acc"), F.lit(1).alias("out_deg"), F.lit(0).alias("in_deg"))
        .unionByName(l5.select(F.col("dst").alias("acc"), F.lit(0).alias("out_deg"), F.lit(1).alias("in_deg")))
        .groupBy("acc").agg(F.sum("out_deg").alias("out_deg"), F.sum("in_deg").alias("in_deg"))
    )
    hubs_df = deg.filter(F.col("out_deg") + F.col("in_deg") > hub_threshold)
    hubs = [r.asDict() for r in hubs_df.orderBy(F.desc("out_deg")).collect()]
    hub_keys = hubs_df.select("acc")
    l6 = (
        l5.join(F.broadcast(hub_keys.withColumnRenamed("acc", "src")), "src", "left_anti")
        .join(F.broadcast(hub_keys.withColumnRenamed("acc", "dst")), "dst", "left_anti")
    )
    edges = l6.select(
        "tx_id", "src", "dst", "ts",
        "amount_paid", F.col("Payment Currency").alias("currency_paid"),
        "amount_received", F.col("Receiving Currency").alias("currency_received"),
        F.col("Payment Format").alias("payment_format"),
        "label",
    ).cache()
    funnel.append({"layer": f"L6 Hub accounts (> {hub_threshold:,} tx)",
                   "rows": edges.count(), "laundering": int(edges.agg(F.sum("label")).first()[0] or 0)})
    l3.unpersist()

    # Data-quality assertions on the final table
    q = edges.agg(
        F.count("*").alias("n"), F.countDistinct("tx_id").alias("n_ids"),
        F.sum((F.col("src") == F.col("dst")).cast("int")).alias("self"),
        F.min("amount_paid").alias("min_paid"),
        F.sum(F.col("ts").isNull().cast("int")).alias("null_ts"),
    ).first()
    checks = {
        "unique_tx_id": q["n"] == q["n_ids"],
        "no_self_transfer": q["self"] == 0,
        "positive_amounts": q["min_paid"] > 0,
        "no_null_timestamp": q["null_ts"] == 0,
    }
    return edges, funnel, checks, hubs


def orphan_accounts(spark: SparkSession, edges: DataFrame, accounts_path: str) -> int:
    """Referential integrity: every transacting account must exist in the accounts table."""
    acc = spark.read.csv(accounts_path, header=True)
    keys = acc.select(account_id("Bank ID", "Account Number").alias("acc")).distinct()
    used = edges.select(F.col("src").alias("acc")).union(edges.select(F.col("dst").alias("acc"))).distinct()
    return used.join(keys, "acc", "left_anti").count()
