"""Build cycle-level analytical tables with DuckDB on top of the Spark outputs.

    python -m pipeline.marts --data-dir data/processed

Spark produced one row per (cycle, step). This step builds one row per cycle with the features an
analyst needs (duration, largest step gap, money returned, payment formats) plus a label-free risk
score. Labels (`label`, pattern types) are kept in separate columns and only used for evaluation.
"""
import argparse
import os

import duckdb

CYCLES_SQL = """
CREATE OR REPLACE TABLE cycles AS
WITH steps AS (
    SELECT * FROM read_parquet('{d}/cycle_edges.parquet')
),
pat AS (
    SELECT s.cycle_key,
           list_sort(list_distinct(list(p.pattern_type))) AS pattern_types
    FROM steps s JOIN read_parquet('{d}/patterns.parquet') p USING (tx_id)
    GROUP BY s.cycle_key
),
agg AS (
    SELECT cycle_key,
           any_value(hops)                                        AS hops,
           max(CASE WHEN step = 1 THEN src END)                   AS origin,
           list(src ORDER BY step)                                AS path,
           min(ts::TIMESTAMP)                                     AS start_ts,
           max(ts::TIMESTAMP)                                     AS end_ts,
           max(gap_h)                                             AS max_gap_h,
           max(CASE WHEN step = 1 THEN amount_paid END)           AS amount_out,
           max(CASE WHEN step = 1 THEN currency_paid END)         AS currency_out,
           max(CASE WHEN step = hops THEN amount_received END)    AS amount_back,
           max(CASE WHEN step = hops THEN currency_received END)  AS currency_back,
           list_sort(list_distinct(list(payment_format)))         AS payment_formats,
           count(DISTINCT currency_paid) + 0                      AS n_currencies,
           sum(label)                                             AS laundering_steps
    FROM steps GROUP BY cycle_key
)
SELECT
    printf('C%d-%05d', a.hops, row_number() OVER (PARTITION BY a.hops ORDER BY a.start_ts, a.cycle_key)) AS cycle_id,
    a.cycle_key, a.hops, a.origin, a.path, a.start_ts, a.end_ts,
    strftime(a.start_ts, '%Y-%m-%d')                                           AS start_day,
    round(epoch(a.end_ts - a.start_ts) / 3600.0, 2)                           AS duration_h,
    round(a.max_gap_h, 2)                                                       AS max_gap_h,
    a.amount_out, a.currency_out, a.amount_back, a.currency_back,
    CASE WHEN a.currency_out = a.currency_back THEN round(a.amount_back / a.amount_out, 4) END AS return_ratio,
    a.payment_formats, a.n_currencies,
    -- evaluation only -------------------------------------------------------
    a.laundering_steps,
    a.laundering_steps = a.hops AS is_laundering,
    coalesce(p.pattern_types, []) AS pattern_types
FROM agg a LEFT JOIN pat p USING (cycle_key)
ORDER BY a.start_ts
"""


# Label-free risk score, designed on the development day (2022-09-05) only and evaluated on the
# other days. `account_cycles` = the largest number of cycles (at the default 24h rule) that any
# account of this cycle takes part in: accounts recycling money again and again are the strongest
# signal. Points are additive so an analyst can read why an alert ranks high.
SCORE_SQL = """
CREATE OR REPLACE TABLE cycles AS
WITH base AS (SELECT * FROM cycles WHERE max_gap_h <= {w}),
acc AS (
    SELECT acc, count(DISTINCT cycle_key) AS n
    FROM (SELECT unnest(path) AS acc, cycle_key FROM base) GROUP BY acc
),
member AS (
    SELECT c.cycle_key, coalesce(max(a.n), 0) AS account_cycles
    FROM (SELECT cycle_key, unnest(path) AS acc FROM cycles) c
    LEFT JOIN acc a USING (acc) GROUP BY c.cycle_key
),
scored AS (
    SELECT c.*, m.account_cycles,
           CASE WHEN m.account_cycles >= 4 THEN 45 ELSE 0 END           AS pts_repeat,
           CASE WHEN list_contains(c.payment_formats, 'ACH') THEN 30 ELSE 0 END AS pts_ach,
           CASE WHEN c.hops = 3 THEN 15 ELSE 0 END                       AS pts_three_hops,
           CASE WHEN c.duration_h < 8 THEN 10 ELSE 0 END                 AS pts_fast
    FROM cycles c JOIN member m USING (cycle_key)
)
SELECT * EXCLUDE (laundering_steps, is_laundering, pattern_types),
       pts_repeat + pts_ach + pts_three_hops + pts_fast AS risk_score,
       laundering_steps, is_laundering, pattern_types
FROM scored ORDER BY start_ts
"""


def build(data_dir: str, db_path: str | None = None, window_hours: int = 24):
    con = duckdb.connect(db_path or ":memory:")
    d = data_dir.replace("\\", "/")
    con.execute(CYCLES_SQL.format(d=d))
    con.execute(SCORE_SQL.format(w=window_hours))
    con.execute(f"COPY cycles TO '{d}/cycles.parquet' (FORMAT parquet, COMPRESSION zstd)")
    n = con.execute("SELECT hops, count(*), sum(is_laundering::int) FROM cycles GROUP BY 1 ORDER BY 1").fetchall()
    print("cycles by hops (n, fully laundering):", n)
    return con


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--data-dir", default="data/processed")
    a = p.parse_args()
    build(a.data_dir)
