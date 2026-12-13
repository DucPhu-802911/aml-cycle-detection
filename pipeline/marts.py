"""Build cycle-level analytical tables with DuckDB on top of the Spark outputs.

    python -m pipeline.marts --data-dir data/processed

Spark produced one row per (cycle, step). This step builds one row per cycle with the features an
analyst needs (duration, largest step gap, money returned, USD-normalised amount, payment formats)
plus BOTH explicitly labeled risk scores (defined in `pipeline/scoring.py`):
  - `risk_score_pit`:   point-in-time trailing 7-day score over ALREADY CLOSED cycles (`end_ts <= t`)
  - `risk_score_batch`: whole-period batch score (all 18 days; retrospective)

Labels (`label`, pattern types) are kept in separate columns and only used for evaluation.
"""
import argparse

import duckdb

from .config import SUPPORTED_CURRENCIES, format_currency_validation_error, fx_case_sql
from .scoring import score_cycles_sql

FX_CASE = fx_case_sql("currency_out")


def _validate_cycle_edge_currencies(con: duckdb.DuckDBPyConnection, d: str) -> None:
    """Reject any NULL or unsupported currency in cycle_edges.parquet before building marts."""
    allowed_sql = ", ".join(
        f"'{cur.replace(chr(39), chr(39) * 2)}'" for cur in SUPPORTED_CURRENCIES
    )
    bad_rows = con.execute(f"""
        SELECT col_name, cur, count(*)::BIGINT AS cnt
        FROM (
            SELECT 'payment_currency' AS col_name, currency_paid AS cur
            FROM read_parquet('{d}/cycle_edges.parquet')
            UNION ALL
            SELECT 'receiving_currency' AS col_name, currency_received AS cur
            FROM read_parquet('{d}/cycle_edges.parquet')
        )
        WHERE cur IS NULL OR cur NOT IN ({allowed_sql})
        GROUP BY col_name, cur
        ORDER BY cnt DESC, col_name, cur NULLS FIRST
    """).fetchall()
    if bad_rows:
        entries = [(str(col), cur, int(cnt)) for col, cur, cnt in bad_rows]
        raise ValueError(format_currency_validation_error(entries, "cycle_edges.parquet"))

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
    a.amount_out, a.currency_out,
    round(a.amount_out * ({fx_case}), 2)                                       AS amount_usd,
    a.amount_back, a.currency_back,
    CASE WHEN a.currency_out = a.currency_back THEN round(a.amount_back / a.amount_out, 4) END AS return_ratio,
    a.payment_formats, a.n_currencies,
    -- evaluation only -------------------------------------------------------
    a.laundering_steps,
    a.laundering_steps = a.hops AS is_laundering,
    coalesce(p.pattern_types, []) AS pattern_types
FROM agg a LEFT JOIN pat p USING (cycle_key)
ORDER BY a.start_ts
"""


# Risk scoring SQL is owned by pipeline/scoring.py (single source of truth).


def build(data_dir: str, db_path: str | None = None, window_hours: int = 24):
    con = duckdb.connect(db_path or ":memory:")
    d = data_dir.replace("\\", "/")
    try:
        _validate_cycle_edge_currencies(con, d)
        con.execute(CYCLES_SQL.format(d=d, fx_case=FX_CASE))
        con.execute(score_cycles_sql(window_hours))
        con.execute(f"COPY cycles TO '{d}/cycles.parquet' (FORMAT parquet, COMPRESSION zstd)")
    except Exception:
        con.close()
        raise
    n = con.execute("SELECT hops, count(*), sum(is_laundering::int) FROM cycles GROUP BY 1 ORDER BY 1").fetchall()
    print("cycles by hops (n, fully laundering):", n)
    return con


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--data-dir", default="data/processed")
    a = p.parse_args()
    build(a.data_dir)
