"""Controlled performance measurements of the cycle search (24h window, 2-3 hops).

    python -m pipeline.benchmark --transactions data/raw/HI-Small_Trans.csv --accounts ... --out data/processed/benchmark.json

Every configuration runs twice and keeps the faster run (first run pays JVM/JIT warm-up).
  1. scaling      : 1, 3, 9 and 18 days of transactions
  2. caching      : edges and 2-step paths cached or recomputed from CSV
  3. partitions   : spark.sql.shuffle.partitions = 4, 16, 64, 200
"""
import argparse
import json
import time

from pyspark.sql import functions as F

from .clean import clean, read_raw
from .cycles import find_cycles
from .spark import get_spark

SUBSETS = [
    ("1 day", "2022-09-05", "2022-09-05"),
    ("3 days", "2022-09-06", "2022-09-08"),
    ("9 days", "2022-09-01", "2022-09-09"),
    ("18 days (full)", "2022-09-01", "2022-09-18"),
]


def timed(fn, runs=2):
    out = []
    for _ in range(runs):
        t = time.time()
        res = fn()
        out.append(time.time() - t)
    return round(min(out), 2), res


def run_search(edges, keep_paths=True):
    c2, c3, counts = find_cycles(edges, 24, keep_paths=keep_paths)
    c2.unpersist(); c3.unpersist()
    return counts


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--transactions", required=True)
    p.add_argument("--out", default="data/processed/benchmark.json")
    p.add_argument("--driver-memory", default="8g")
    a = p.parse_args()

    spark = get_spark(driver_memory=a.driver_memory, shuffle_partitions=16)
    edges, _, _, _ = clean(read_raw(spark, a.transactions), 1000)
    day = F.date_format("ts", "yyyy-MM-dd")
    res = {"cores": spark.sparkContext.defaultParallelism, "spark": spark.version,
           "driver_memory": a.driver_memory, "scaling": [], "caching": [], "partitions": []}

    for name, d0, d1 in SUBSETS:
        sub = edges.filter((day >= d0) & (day <= d1)).cache()
        n = sub.count()
        sec, counts = timed(lambda: run_search(sub))
        res["scaling"].append({"subset": name, "transactions": n, "seconds": sec, **counts})
        print("scaling", res["scaling"][-1], flush=True)
        sub.unpersist()

    # caching: edges cached (as produced by clean) vs recomputed from the CSV on every action
    for label, cache_edges, keep_paths in [
        ("Nothing cached", False, False),
        ("Edges only", True, False),
        ("2-step paths only", False, True),
        ("Edges + 2-step paths", True, True),
    ]:
        if not cache_edges:
            edges.unpersist(blocking=True)
        else:
            edges.cache().count()
        sec, _ = timed(lambda: run_search(edges, keep_paths))
        res["caching"].append({"config": label, "seconds": sec})
        print("caching", res["caching"][-1], flush=True)

    edges.cache().count()
    for n_parts in [4, 16, 64, 200]:
        spark.conf.set("spark.sql.shuffle.partitions", str(n_parts))
        sec, _ = timed(lambda: run_search(edges))
        res["partitions"].append({"shuffle_partitions": n_parts, "seconds": sec})
        print("partitions", res["partitions"][-1], flush=True)

    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=2)
    spark.stop()


if __name__ == "__main__":
    main()
