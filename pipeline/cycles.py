"""Round-trip detection with bounded multi-step self-joins.

A k-step cycle is a chain of transactions t1 -> t2 [-> t3] where the receiver of each step is the
sender of the next, every step happens within `window_hours` after the previous one, and the last
receiver is the first sender. Searching once at the widest window and storing the largest step gap
(`max_gap_h`) means the cycle set of any smaller window W is simply `max_gap_h <= W`.
"""
from pyspark.sql import DataFrame, functions as F

EDGE_COLS = ["tx_id", "src", "dst", "ts", "amount_paid", "currency_paid",
             "amount_received", "currency_received", "payment_format", "label"]


def _step(edges: DataFrame, i: int) -> DataFrame:
    return edges.select(*[F.col(c).alias(f"{c}{i}") for c in EDGE_COLS])


def find_cycles(edges: DataFrame, window_hours: int, keep_paths: bool = True):
    """Returns (cycles2, cycles3, counts). Each cycle row is wide: columns suffixed 1..k per step."""
    w = F.expr(f"INTERVAL {window_hours} HOURS")
    e1, e2, e3 = _step(edges, 1), _step(edges, 2), _step(edges, 3)

    # Join step 1 -> step 2 on receiver = next sender, within the time window
    paths2 = e1.join(
        e2,
        (F.col("dst1") == F.col("src2"))
        & (F.col("ts2") >= F.col("ts1")) & (F.col("ts2") <= F.col("ts1") + w)
        & (F.col("tx_id1") != F.col("tx_id2")),
    )
    if keep_paths:
        paths2 = paths2.cache()
    n_paths2 = paths2.count()

    # 2-step cycles: the second step returns to the first sender
    c2 = (paths2.filter(F.col("dst2") == F.col("src1"))
          .withColumn("cycle_key", F.array_sort(F.array("tx_id1", "tx_id2")))
          .dropDuplicates(["cycle_key"]))

    # 3-step cycles: join a third step on two keys (next sender AND return to origin)
    open2 = paths2.filter(F.col("dst2") != F.col("src1"))
    c3 = (open2.join(
            e3,
            (F.col("dst2") == F.col("src3")) & (F.col("dst3") == F.col("src1"))
            & (F.col("ts3") >= F.col("ts2")) & (F.col("ts3") <= F.col("ts2") + w)
            & (F.col("tx_id3") != F.col("tx_id1")) & (F.col("tx_id3") != F.col("tx_id2")))
          .withColumn("cycle_key", F.array_sort(F.array("tx_id1", "tx_id2", "tx_id3")))
          .dropDuplicates(["cycle_key"]))

    c2, c3 = c2.cache(), c3.cache()
    counts = {"paths2": n_paths2, "cycles2": c2.count(), "cycles3": c3.count()}
    if keep_paths:
        paths2.unpersist()
    return c2, c3, counts


def to_long(c: DataFrame, k: int) -> DataFrame:
    """Wide cycle rows -> one row per (cycle, step), with the gap to the previous step in hours."""
    steps = []
    for i in range(1, k + 1):
        gap = (F.lit(0.0) if i == 1 else
               (F.col(f"ts{i}").cast("long") - F.col(f"ts{i-1}").cast("long")) / 3600.0)
        steps.append(c.select(
            F.concat_ws("-", F.col("cycle_key").cast("array<string>")).alias("cycle_key"),
            F.lit(k).alias("hops"), F.lit(i).alias("step"),
            *[F.col(f"{col}{i}").alias(col) for col in EDGE_COLS],
            gap.alias("gap_h"),
        ))
    out = steps[0]
    for s in steps[1:]:
        out = out.unionByName(s)
    return out
