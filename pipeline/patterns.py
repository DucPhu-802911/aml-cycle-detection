"""Parse HI-Small_Patterns.txt (labelled laundering attempts) into (tx_id, pattern) rows."""
import csv
import os
import tempfile

from pyspark.sql import DataFrame, SparkSession, functions as F, types as T

from .config import RAW_COLUMNS

META_COLUMNS = ["pattern_id", "pattern_type", "pattern_desc"]


def parse_patterns(path: str) -> list[list[str]]:
    rows, pid, ptype, desc = [], -1, None, None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith("BEGIN"):
                pid += 1
                head = line.replace("BEGIN LAUNDERING ATTEMPT - ", "").split(":")
                ptype = head[0].strip()
                desc = head[1].strip() if len(head) > 1 else ""
            elif line and not line.startswith("END"):
                rows.append([str(pid), ptype, desc] + line.split(","))
    return rows


def read_patterns(spark: SparkSession, path: str) -> DataFrame:
    """The parsed rows go through a temporary CSV that Spark reads natively, so no Python worker
    process is needed (Python workers are fragile on Windows). The tx_id hash is computed from the
    same raw strings as the transactions file, so pattern rows join back to transactions."""
    rows = parse_patterns(path)
    tmp = os.path.join(tempfile.mkdtemp(prefix="patterns_"), "patterns.csv")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows(rows)
    schema = T.StructType([T.StructField(c, T.StringType()) for c in META_COLUMNS + RAW_COLUMNS])
    df = spark.read.csv(tmp, schema=schema, header=False)
    return df.select(
        F.xxhash64(*[F.col(c) for c in RAW_COLUMNS]).alias("tx_id"),
        F.col("pattern_id").cast("int").alias("pattern_id"), "pattern_type", "pattern_desc",
    ).cache()
