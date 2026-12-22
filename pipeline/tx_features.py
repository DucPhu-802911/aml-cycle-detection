"""Leak-free past-only (<= t) transaction-level AML feature engineering in DuckDB.

Single source of truth shared between offline training/evaluation (HI-Small, LI-Small)
and online stateless scoring (POST /api/score). Uses only DuckDB + NumPy so it runs
identically inside the lightweight Render serving container.

Memory & performance design:
  Normalizes accounts/banks to compact INT32 IDs and computes rolling windows in staged
  temp tables (freeing intermediates after each stage), so 5M-7M rows run in seconds
  within a few GB of RAM and 20k API rows run in < 100 ms.

Causality guarantee:
  Every feature for a transaction at timestamp `t` is computed strictly from events
  with timestamp <= t (and never uses `Is Laundering` or any label-derived statistics).
  Shuffling, mutating, or deleting any rows with timestamp > t leaves all features at
  <= t bit-for-bit unchanged.
"""
from __future__ import annotations

from typing import Sequence

import duckdb
import numpy as np

from pipeline.config import SUPPORTED_CURRENCIES, fx_case_sql

PAYMENT_FORMATS: tuple[str, ...] = (
    "ACH",
    "Cheque",
    "Credit Card",
    "Cash",
    "Reinvestment",
    "Wire",
    "Bitcoin",
)
PAYMENT_FORMAT_TO_ID: dict[str, int] = {v: i for i, v in enumerate(PAYMENT_FORMATS)}

CURRENCIES: tuple[str, ...] = SUPPORTED_CURRENCIES
CURRENCY_TO_ID: dict[str, int] = {v: i for i, v in enumerate(CURRENCIES)}

# Canonical ordered feature list used for both LightGBM training and NumPy serving
FEATURE_NAMES: tuple[str, ...] = (
    # Transaction & amount basics
    "log_amount_usd",
    "amount_is_round",
    "fx_implied_ratio",
    "hour_of_day",
    # Format / currency / bank-pair
    "payment_format_id",
    "is_ach",
    "payment_currency_id",
    "receiving_currency_id",
    "is_cross_currency",
    "is_same_bank",
    "is_self_transfer",
    "bank_pair_cnt_24h",
    # Sender (src) outgoing degree & amounts over 1h / 24h / 7d
    "src_out_cnt_1h",
    "src_out_cnt_24h",
    "src_out_cnt_7d",
    "src_out_amt_1h",
    "src_out_amt_24h",
    "src_out_amt_7d",
    # Receiver (dst) incoming degree & amounts over 1h / 24h / 7d
    "dst_in_cnt_1h",
    "dst_in_cnt_24h",
    "dst_in_cnt_7d",
    "dst_in_amt_1h",
    "dst_in_amt_24h",
    "dst_in_amt_7d",
    # Cross-role degree & amounts (pass-through / mule signals)
    "src_in_cnt_1h",
    "src_in_cnt_24h",
    "src_in_cnt_7d",
    "src_in_amt_1h",
    "src_in_amt_24h",
    "src_in_amt_7d",
    "dst_out_cnt_1h",
    "dst_out_cnt_24h",
    "dst_out_cnt_7d",
    "dst_out_amt_24h",
    "dst_out_amt_7d",
    # Counterparties & pair familiarity
    "pair_cnt_24h",
    "pair_cnt_7d",
    "pair_is_new_7d",
    "src_unique_dst_1h",
    "src_unique_dst_24h",
    "src_unique_dst_7d",
    "dst_unique_src_1h",
    "dst_unique_src_24h",
    "dst_unique_src_7d",
    "src_unique_src_24h",
    "dst_unique_dst_24h",
    # Fan-in / fan-out bursts
    "src_fanout_burst_1h_24h",
    "dst_fanin_burst_1h_24h",
    "src_out_unique_ratio_24h",
    "dst_in_unique_ratio_24h",
    # Round-trip & gather-scatter signals (strictly <= t)
    "rev_pair_cnt_24h",
    "rev_pair_cnt_7d",
    "rev_pair_amt_24h",
    "rev_pair_min_gap_h",
    "rev_pair_amt_ratio",
    "src_pass_through_cnt_24h",
    "src_gather_scatter_24h",
    "dst_gather_scatter_24h",
    "src_in_to_out_amt_match_24h",
    # Amount novelty
    "src_amt_vs_mean_7d",
    "dst_amt_vs_mean_7d",
    "src_amt_z_7d",
    # Time since last tx (capped at 7d = 604800s; -1 if no prior tx)
    "src_sec_since_last_out",
    "dst_sec_since_last_in",
    "src_sec_since_last_in",
    # Rolling in/out ratios
    "src_inout_cnt_ratio_24h",
    "src_inout_amt_ratio_24h",
    "src_inout_amt_ratio_7d",
    "dst_inout_cnt_ratio_24h",
    "dst_inout_amt_ratio_24h",
)

CATEGORICAL_FEATURES: tuple[str, ...] = (
    "payment_format_id",
    "payment_currency_id",
    "receiving_currency_id",
)

MAX_GAP_SEC = 7 * 86400.0  # 604800s (7 days)


def _fx_case_sql(col: str) -> str:
    return fx_case_sql(col)


def _validate_source_currencies(con: duckdb.DuckDBPyConnection, source_table: str) -> None:
    """Reject any NULL or unsupported currency in source_table before feature computation."""
    allowed_sql = ", ".join(
        f"'{cur.replace(chr(39), chr(39) * 2)}'" for cur in SUPPORTED_CURRENCIES
    )
    bad_rows = con.execute(f"""
        SELECT DISTINCT cur FROM (
            SELECT payment_currency AS cur FROM {source_table}
            UNION ALL
            SELECT receiving_currency AS cur FROM {source_table}
        )
        WHERE cur IS NULL OR cur NOT IN ({allowed_sql})
        ORDER BY cur NULLS FIRST
        LIMIT 20
    """).fetchall()
    if bad_rows:
        bad = [r[0] for r in bad_rows]
        supported = ", ".join(SUPPORTED_CURRENCIES)
        raise ValueError(
            f"Unsupported currency value(s) {bad}. Supported currencies: {supported}."
        )


def _map_case_sql(col: str, mapping: dict[str, int], default_val: int) -> str:
    whens = " ".join(f"WHEN '{k}' THEN {v}" for k, v in mapping.items())
    return f"CASE {col} {whens} ELSE {default_val} END"


def _build_distinct_sweep_table(
    con: duckdb.DuckDBPyConnection,
    out_table: str,
    acc_col: str,
    peer_col: str,
    window_sec: int,
) -> None:
    """Create compact TEMP TABLE `(acc_id INT32, ev_ts BIGINT, cnt INT32)` for exact [t - W, t] distinct count.

    Uses the causal +1/-1 interval sweep:
      +1 at t_j when prev_ts is NULL or (t_j - prev_ts) > W
      -1 at t_j + W + 1 when next_ts is NULL or (next_ts - t_j) > W
    Mathematically 100% causal (zero future leakage) and exact.
    """
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE {out_table} AS
        WITH dedup AS (
            SELECT {acc_col} AS acc_id, {peer_col} AS peer_id, ts_epoch
            FROM _tx_norm
            GROUP BY {acc_col}, {peer_col}, ts_epoch
        ),
        gaps AS (
            SELECT acc_id, peer_id, ts_epoch,
                   LAG(ts_epoch) OVER (PARTITION BY acc_id, peer_id ORDER BY ts_epoch) AS prev_ts,
                   LEAD(ts_epoch) OVER (PARTITION BY acc_id, peer_id ORDER BY ts_epoch) AS next_ts
            FROM dedup
        ),
        deltas AS (
            SELECT acc_id, ts_epoch AS ev_ts, 1::INT AS delta
            FROM gaps
            WHERE prev_ts IS NULL OR (ts_epoch - prev_ts) > {window_sec}
            UNION ALL
            SELECT acc_id, ts_epoch + {window_sec} + 1 AS ev_ts, -1::INT AS delta
            FROM gaps
            WHERE next_ts IS NULL OR (next_ts - ts_epoch) > {window_sec}
        ),
        agg AS (
            SELECT acc_id, ev_ts, SUM(delta)::INT AS net_delta
            FROM deltas
            GROUP BY acc_id, ev_ts
        )
        SELECT acc_id, ev_ts,
               SUM(net_delta) OVER (PARTITION BY acc_id ORDER BY ev_ts ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)::INT AS cnt
        FROM agg
    """)


def materialize_features_table(
    con: duckdb.DuckDBPyConnection,
    source_table: str = "raw_tx",
    out_table: str = "tx_features",
    hour_col: str | None = None,
) -> None:
    """Materialize `out_table(row_id, <FEATURE_NAMES>)` in staged, low-memory DuckDB steps.

    `source_table` must expose columns:
      row_id (BIGINT), ts (TIMESTAMP), from_bank (VARCHAR), from_account (VARCHAR),
      to_bank (VARCHAR), to_account (VARCHAR), amount_received (DOUBLE),
      receiving_currency (VARCHAR), amount_paid (DOUBLE), payment_currency (VARCHAR),
      payment_format (VARCHAR).
    When `hour_col` names a nullable TINYINT column, a non-NULL value there is the row's local hour of
    day; time windows and gaps still use `ts`. Otherwise hour_of_day is the hour of `ts`.
    """
    _validate_source_currencies(con, source_table)
    fx_paid = _fx_case_sql("payment_currency")
    fx_recv = _fx_case_sql("receiving_currency")
    fmt_id = _map_case_sql("payment_format", PAYMENT_FORMAT_TO_ID, len(PAYMENT_FORMATS))
    pcur_id = _map_case_sql("payment_currency", CURRENCY_TO_ID, len(CURRENCIES))
    rcur_id = _map_case_sql("receiving_currency", CURRENCY_TO_ID, len(CURRENCIES))

    hour_sql = f"coalesce({hour_col}, EXTRACT(HOUR FROM ts))" if hour_col else "EXTRACT(HOUR FROM ts)"
    con.execute("SET preserve_insertion_order=false")

    # Stage 1: Normalize transactions ONCE with compact INT32 account & bank IDs
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE _tx_str AS
        SELECT
            row_id::BIGINT AS row_id,
            CAST(epoch(ts) AS BIGINT) AS ts_epoch,
            {hour_sql}::TINYINT AS hour_of_day,
            coalesce(TRY_CAST(from_bank AS BIGINT)::VARCHAR, trim(from_bank)) AS fb,
            coalesce(TRY_CAST(to_bank AS BIGINT)::VARCHAR, trim(to_bank)) AS tb,
            coalesce(TRY_CAST(from_bank AS BIGINT)::VARCHAR, trim(from_bank)) || '_' || trim(from_account) AS src_str,
            coalesce(TRY_CAST(to_bank AS BIGINT)::VARCHAR, trim(to_bank)) || '_' || trim(to_account) AS dst_str,
            greatest(coalesce(amount_paid, 0.0), 0.0)::DOUBLE AS amount_paid,
            (greatest(coalesce(amount_paid, 0.0), 0.0) * ({fx_paid}))::DOUBLE AS amount_usd,
            (greatest(coalesce(amount_received, 0.0), 0.0) * ({fx_recv}))::DOUBLE AS amount_recv_usd,
            ln(1.0 + greatest(coalesce(amount_paid, 0.0), 0.0) * ({fx_paid}))::DOUBLE AS log_amount_usd,
            ({fmt_id})::TINYINT AS payment_format_id,
            (CASE WHEN payment_format = 'ACH' THEN 1 ELSE 0 END)::TINYINT AS is_ach,
            ({pcur_id})::TINYINT AS payment_currency_id,
            ({rcur_id})::TINYINT AS receiving_currency_id,
            (CASE WHEN payment_currency <> receiving_currency THEN 1 ELSE 0 END)::TINYINT AS is_cross_currency
        FROM {source_table}
    """)

    con.execute("""
        CREATE OR REPLACE TEMP TABLE _acc_dict AS
        SELECT acc_str, (row_number() OVER (ORDER BY acc_str))::INT AS acc_id
        FROM (SELECT src_str AS acc_str FROM _tx_str UNION SELECT dst_str AS acc_str FROM _tx_str)
    """)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _bank_dict AS
        SELECT bank_str, (row_number() OVER (ORDER BY bank_str))::INT AS bank_id
        FROM (SELECT fb AS bank_str FROM _tx_str UNION SELECT tb AS bank_str FROM _tx_str)
    """)

    con.execute("""
        CREATE OR REPLACE TEMP TABLE _tx_norm AS
        SELECT
            t.row_id,
            t.ts_epoch,
            t.hour_of_day,
            fb.bank_id AS from_bank_id,
            tb.bank_id AS to_bank_id,
            sa.acc_id AS src_id,
            da.acc_id AS dst_id,
            t.amount_paid,
            t.amount_usd,
            t.amount_recv_usd,
            t.log_amount_usd,
            t.payment_format_id,
            t.is_ach,
            t.payment_currency_id,
            t.receiving_currency_id,
            t.is_cross_currency
        FROM _tx_str t
        JOIN _acc_dict sa ON sa.acc_str = t.src_str
        JOIN _acc_dict da ON da.acc_str = t.dst_str
        JOIN _bank_dict fb ON fb.bank_str = t.fb
        JOIN _bank_dict tb ON tb.bank_str = t.tb
    """)
    con.execute("DROP TABLE _tx_str")
    con.execute("DROP TABLE _acc_dict")
    con.execute("DROP TABLE _bank_dict")

    # Stage 2: Unified per-account rolling 1h/24h/7d in/out stats (strictly <= t)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _acc_stats AS
        WITH acc_events AS (
            SELECT src_id AS acc_id, ts_epoch, 1::INT AS is_out, 0::INT AS is_in,
                   amount_usd AS out_amt, 0.0::DOUBLE AS in_amt,
                   log_amount_usd AS out_log_amt
            FROM _tx_norm
            UNION ALL
            SELECT dst_id AS acc_id, ts_epoch, 0::INT AS is_out, 1::INT AS is_in,
                   0.0::DOUBLE AS out_amt, amount_usd AS in_amt,
                   0.0::DOUBLE AS out_log_amt
            FROM _tx_norm
        ),
        acc_ts_agg AS (
            SELECT
                acc_id,
                ts_epoch,
                SUM(is_out)::INT AS n_out,
                SUM(is_in)::INT AS n_in,
                SUM(out_amt)::DOUBLE AS s_out_amt,
                SUM(in_amt)::DOUBLE AS s_in_amt,
                SUM(CASE WHEN is_out = 1 THEN out_log_amt ELSE 0.0 END)::DOUBLE AS s_out_log,
                SUM(CASE WHEN is_out = 1 THEN out_log_amt * out_log_amt ELSE 0.0 END)::DOUBLE AS s_out_log2,
                MAX(CASE WHEN is_out = 1 THEN ts_epoch ELSE NULL END) AS out_ts_here,
                MAX(CASE WHEN is_in = 1 THEN ts_epoch ELSE NULL END) AS in_ts_here
            FROM acc_events
            GROUP BY acc_id, ts_epoch
        )
        SELECT
            acc_id,
            ts_epoch,
            n_out AS same_ts_out,
            n_in AS same_ts_in,
            SUM(n_out) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 3600 PRECEDING AND CURRENT ROW)::INT AS out_cnt_1h,
            SUM(n_out) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 86400 PRECEDING AND CURRENT ROW)::INT AS out_cnt_24h,
            SUM(n_out) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW)::INT AS out_cnt_7d,
            SUM(s_out_amt) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 3600 PRECEDING AND CURRENT ROW)::DOUBLE AS out_amt_1h,
            SUM(s_out_amt) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 86400 PRECEDING AND CURRENT ROW)::DOUBLE AS out_amt_24h,
            SUM(s_out_amt) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW)::DOUBLE AS out_amt_7d,
            SUM(n_in) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 3600 PRECEDING AND CURRENT ROW)::INT AS in_cnt_1h,
            SUM(n_in) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 86400 PRECEDING AND CURRENT ROW)::INT AS in_cnt_24h,
            SUM(n_in) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW)::INT AS in_cnt_7d,
            SUM(s_in_amt) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 3600 PRECEDING AND CURRENT ROW)::DOUBLE AS in_amt_1h,
            SUM(s_in_amt) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 86400 PRECEDING AND CURRENT ROW)::DOUBLE AS in_amt_24h,
            SUM(s_in_amt) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW)::DOUBLE AS in_amt_7d,
            SUM(s_out_log) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW)::DOUBLE AS out_log_sum_7d,
            SUM(s_out_log2) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW)::DOUBLE AS out_log2_sum_7d,
            MAX(out_ts_here) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND 1 PRECEDING) AS prev_out_ts,
            MAX(in_ts_here) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND 1 PRECEDING) AS prev_in_ts,
            MAX(in_ts_here) OVER (PARTITION BY acc_id ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW) AS latest_in_ts
        FROM acc_ts_agg
    """)

    con.execute("""
        CREATE OR REPLACE TEMP TABLE _f_acc AS
        SELECT
            t.row_id,
            sa.same_ts_out AS src_same_ts_out,
            sa.out_cnt_1h AS src_out_cnt_1h,
            sa.out_cnt_24h AS src_out_cnt_24h,
            sa.out_cnt_7d AS src_out_cnt_7d,
            sa.out_amt_1h AS src_out_amt_1h,
            sa.out_amt_24h AS src_out_amt_24h,
            sa.out_amt_7d AS src_out_amt_7d,
            sa.in_cnt_1h AS src_in_cnt_1h,
            sa.in_cnt_24h AS src_in_cnt_24h,
            sa.in_cnt_7d AS src_in_cnt_7d,
            sa.in_amt_1h AS src_in_amt_1h,
            sa.in_amt_24h AS src_in_amt_24h,
            sa.in_amt_7d AS src_in_amt_7d,
            sa.out_log_sum_7d AS src_out_log_sum_7d,
            sa.out_log2_sum_7d AS src_out_log2_sum_7d,
            sa.prev_out_ts AS src_prev_out_ts,
            sa.latest_in_ts AS src_latest_in_ts,
            da.same_ts_in AS dst_same_ts_in,
            da.in_cnt_1h AS dst_in_cnt_1h,
            da.in_cnt_24h AS dst_in_cnt_24h,
            da.in_cnt_7d AS dst_in_cnt_7d,
            da.in_amt_1h AS dst_in_amt_1h,
            da.in_amt_24h AS dst_in_amt_24h,
            da.in_amt_7d AS dst_in_amt_7d,
            da.out_cnt_1h AS dst_out_cnt_1h,
            da.out_cnt_24h AS dst_out_cnt_24h,
            da.out_cnt_7d AS dst_out_cnt_7d,
            da.out_amt_24h AS dst_out_amt_24h,
            da.out_amt_7d AS dst_out_amt_7d,
            da.prev_in_ts AS dst_prev_in_ts
        FROM _tx_norm t
        JOIN _acc_stats sa ON sa.acc_id = t.src_id AND sa.ts_epoch = t.ts_epoch
        JOIN _acc_stats da ON da.acc_id = t.dst_id AND da.ts_epoch = t.ts_epoch
    """)
    con.execute("DROP TABLE _acc_stats")

    # Stage 3: Pair familiarity + reverse-pair round-trip + bank-pair 24h volume
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _pair_stats AS
        WITH pair_agg AS (
            SELECT
                least(src_id, dst_id) AS u,
                greatest(src_id, dst_id) AS v,
                ts_epoch,
                SUM(CASE WHEN src_id <= dst_id THEN 1 ELSE 0 END)::INT AS fwd_n,
                SUM(CASE WHEN src_id > dst_id THEN 1 ELSE 0 END)::INT AS bwd_n,
                SUM(CASE WHEN src_id <= dst_id THEN amount_usd ELSE 0.0 END)::DOUBLE AS fwd_amt,
                SUM(CASE WHEN src_id > dst_id THEN amount_usd ELSE 0.0 END)::DOUBLE AS bwd_amt,
                MAX(CASE WHEN src_id <= dst_id THEN ts_epoch ELSE NULL END) AS fwd_ts_here,
                MAX(CASE WHEN src_id > dst_id THEN ts_epoch ELSE NULL END) AS bwd_ts_here
            FROM _tx_norm
            GROUP BY least(src_id, dst_id), greatest(src_id, dst_id), ts_epoch
        )
        SELECT
            u, v, ts_epoch,
            SUM(fwd_n) OVER (PARTITION BY u, v ORDER BY ts_epoch RANGE BETWEEN 86400 PRECEDING AND CURRENT ROW)::INT AS fwd_cnt_24h,
            SUM(fwd_n) OVER (PARTITION BY u, v ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW)::INT AS fwd_cnt_7d,
            SUM(fwd_amt) OVER (PARTITION BY u, v ORDER BY ts_epoch RANGE BETWEEN 86400 PRECEDING AND CURRENT ROW)::DOUBLE AS fwd_amt_24h,
            SUM(bwd_n) OVER (PARTITION BY u, v ORDER BY ts_epoch RANGE BETWEEN 86400 PRECEDING AND CURRENT ROW)::INT AS bwd_cnt_24h,
            SUM(bwd_n) OVER (PARTITION BY u, v ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW)::INT AS bwd_cnt_7d,
            SUM(bwd_amt) OVER (PARTITION BY u, v ORDER BY ts_epoch RANGE BETWEEN 86400 PRECEDING AND CURRENT ROW)::DOUBLE AS bwd_amt_24h,
            MAX(fwd_ts_here) OVER (PARTITION BY u, v ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW) AS last_fwd_ts,
            MAX(bwd_ts_here) OVER (PARTITION BY u, v ORDER BY ts_epoch RANGE BETWEEN 604800 PRECEDING AND CURRENT ROW) AS last_bwd_ts
        FROM pair_agg
    """)

    con.execute("""
        CREATE OR REPLACE TEMP TABLE _bp_stats AS
        WITH bp_agg AS (
            SELECT from_bank_id, to_bank_id, ts_epoch, COUNT(*)::INT AS n
            FROM _tx_norm
            GROUP BY from_bank_id, to_bank_id, ts_epoch
        )
        SELECT
            from_bank_id, to_bank_id, ts_epoch,
            SUM(n) OVER (PARTITION BY from_bank_id, to_bank_id ORDER BY ts_epoch RANGE BETWEEN 86400 PRECEDING AND CURRENT ROW)::INT AS bp_cnt_24h
        FROM bp_agg
    """)

    con.execute("""
        CREATE OR REPLACE TEMP TABLE _f_pair AS
        SELECT
            t.row_id,
            CASE WHEN t.src_id <= t.dst_id THEN ps.fwd_cnt_24h ELSE ps.bwd_cnt_24h END AS pair_cnt_24h,
            CASE WHEN t.src_id <= t.dst_id THEN ps.fwd_cnt_7d ELSE ps.bwd_cnt_7d END AS pair_cnt_7d,
            CASE WHEN t.src_id = t.dst_id THEN 0
                 WHEN t.src_id < t.dst_id THEN ps.bwd_cnt_24h
                 ELSE ps.fwd_cnt_24h END AS rev_pair_cnt_24h,
            CASE WHEN t.src_id = t.dst_id THEN 0
                 WHEN t.src_id < t.dst_id THEN ps.bwd_cnt_7d
                 ELSE ps.fwd_cnt_7d END AS rev_pair_cnt_7d,
            CASE WHEN t.src_id = t.dst_id THEN 0.0
                 WHEN t.src_id < t.dst_id THEN ps.bwd_amt_24h
                 ELSE ps.fwd_amt_24h END AS rev_pair_amt_24h,
            CASE WHEN t.src_id = t.dst_id THEN NULL
                 WHEN t.src_id < t.dst_id THEN ps.last_bwd_ts
                 ELSE ps.last_fwd_ts END AS rev_pair_last_ts,
            bp.bp_cnt_24h AS bank_pair_cnt_24h
        FROM _tx_norm t
        JOIN _pair_stats ps
          ON ps.u = least(t.src_id, t.dst_id)
         AND ps.v = greatest(t.src_id, t.dst_id)
         AND ps.ts_epoch = t.ts_epoch
        JOIN _bp_stats bp
          ON bp.from_bank_id = t.from_bank_id
         AND bp.to_bank_id = t.to_bank_id
         AND bp.ts_epoch = t.ts_epoch
    """)
    con.execute("DROP TABLE _pair_stats")
    con.execute("DROP TABLE _bp_stats")

    # Stage 4: Exact causal distinct counterparties (one window at a time -> tiny peak RAM)
    # 4a. Distinct recipients (src -> dst) over 1h, 24h, 7d (and dst's outgoing unique recipients in 24h)
    _build_distinct_sweep_table(con, "_u_tmp", "src_id", "dst_id", 3600)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _f_u1 AS
        SELECT t.row_id, coalesce(u.cnt, 0)::INT AS src_unique_dst_1h
        FROM _tx_norm t
        ASOF LEFT JOIN _u_tmp u ON u.acc_id = t.src_id AND t.ts_epoch >= u.ev_ts
    """)
    con.execute("DROP TABLE _u_tmp")

    _build_distinct_sweep_table(con, "_u_tmp", "src_id", "dst_id", 86400)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _f_u2 AS
        SELECT t.row_id,
               coalesce(u1.cnt, 0)::INT AS src_unique_dst_24h,
               coalesce(u2.cnt, 0)::INT AS dst_unique_dst_24h
        FROM _tx_norm t
        ASOF LEFT JOIN _u_tmp u1 ON u1.acc_id = t.src_id AND t.ts_epoch >= u1.ev_ts
        ASOF LEFT JOIN _u_tmp u2 ON u2.acc_id = t.dst_id AND t.ts_epoch >= u2.ev_ts
    """)
    con.execute("DROP TABLE _u_tmp")

    _build_distinct_sweep_table(con, "_u_tmp", "src_id", "dst_id", 604800)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _f_u3 AS
        SELECT t.row_id, coalesce(u.cnt, 0)::INT AS src_unique_dst_7d
        FROM _tx_norm t
        ASOF LEFT JOIN _u_tmp u ON u.acc_id = t.src_id AND t.ts_epoch >= u.ev_ts
    """)
    con.execute("DROP TABLE _u_tmp")

    # 4b. Distinct senders (dst <- src) over 1h, 24h, 7d (and src's incoming unique senders in 24h)
    _build_distinct_sweep_table(con, "_u_tmp", "dst_id", "src_id", 3600)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _f_u4 AS
        SELECT t.row_id, coalesce(u.cnt, 0)::INT AS dst_unique_src_1h
        FROM _tx_norm t
        ASOF LEFT JOIN _u_tmp u ON u.acc_id = t.dst_id AND t.ts_epoch >= u.ev_ts
    """)
    con.execute("DROP TABLE _u_tmp")

    _build_distinct_sweep_table(con, "_u_tmp", "dst_id", "src_id", 86400)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _f_u5 AS
        SELECT t.row_id,
               coalesce(u1.cnt, 0)::INT AS dst_unique_src_24h,
               coalesce(u2.cnt, 0)::INT AS src_unique_src_24h
        FROM _tx_norm t
        ASOF LEFT JOIN _u_tmp u1 ON u1.acc_id = t.dst_id AND t.ts_epoch >= u1.ev_ts
        ASOF LEFT JOIN _u_tmp u2 ON u2.acc_id = t.src_id AND t.ts_epoch >= u2.ev_ts
    """)
    con.execute("DROP TABLE _u_tmp")

    _build_distinct_sweep_table(con, "_u_tmp", "dst_id", "src_id", 604800)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _f_u6 AS
        SELECT t.row_id, coalesce(u.cnt, 0)::INT AS dst_unique_src_7d
        FROM _tx_norm t
        ASOF LEFT JOIN _u_tmp u ON u.acc_id = t.dst_id AND t.ts_epoch >= u.ev_ts
    """)
    con.execute("DROP TABLE _u_tmp")

    # Stage 5: Final feature assembly (float32 columns aligned by row_id)
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE {out_table} AS
        SELECT
            t.row_id,
            -- Transaction & amount basics
            t.log_amount_usd::FLOAT AS log_amount_usd,
            (CASE WHEN t.amount_paid >= 100.0 AND abs(t.amount_paid - round(t.amount_paid / 100.0) * 100.0) < 0.01 THEN 1.0 ELSE 0.0 END)::FLOAT AS amount_is_round,
            (CASE WHEN t.amount_usd > 0 THEN least(t.amount_recv_usd / t.amount_usd, 10.0) ELSE 1.0 END)::FLOAT AS fx_implied_ratio,
            t.hour_of_day::FLOAT AS hour_of_day,
            -- Format / currency / bank-pair
            t.payment_format_id::FLOAT AS payment_format_id,
            t.is_ach::FLOAT AS is_ach,
            t.payment_currency_id::FLOAT AS payment_currency_id,
            t.receiving_currency_id::FLOAT AS receiving_currency_id,
            t.is_cross_currency::FLOAT AS is_cross_currency,
            (CASE WHEN t.from_bank_id = t.to_bank_id THEN 1.0 ELSE 0.0 END)::FLOAT AS is_same_bank,
            (CASE WHEN t.src_id = t.dst_id THEN 1.0 ELSE 0.0 END)::FLOAT AS is_self_transfer,
            p.bank_pair_cnt_24h::FLOAT AS bank_pair_cnt_24h,
            -- Sender outgoing 1h/24h/7d
            a.src_out_cnt_1h::FLOAT AS src_out_cnt_1h,
            a.src_out_cnt_24h::FLOAT AS src_out_cnt_24h,
            a.src_out_cnt_7d::FLOAT AS src_out_cnt_7d,
            ln(1.0 + greatest(a.src_out_amt_1h, 0.0))::FLOAT AS src_out_amt_1h,
            ln(1.0 + greatest(a.src_out_amt_24h, 0.0))::FLOAT AS src_out_amt_24h,
            ln(1.0 + greatest(a.src_out_amt_7d, 0.0))::FLOAT AS src_out_amt_7d,
            -- Receiver incoming 1h/24h/7d
            a.dst_in_cnt_1h::FLOAT AS dst_in_cnt_1h,
            a.dst_in_cnt_24h::FLOAT AS dst_in_cnt_24h,
            a.dst_in_cnt_7d::FLOAT AS dst_in_cnt_7d,
            ln(1.0 + greatest(a.dst_in_amt_1h, 0.0))::FLOAT AS dst_in_amt_1h,
            ln(1.0 + greatest(a.dst_in_amt_24h, 0.0))::FLOAT AS dst_in_amt_24h,
            ln(1.0 + greatest(a.dst_in_amt_7d, 0.0))::FLOAT AS dst_in_amt_7d,
            -- Cross-role degree & amounts
            a.src_in_cnt_1h::FLOAT AS src_in_cnt_1h,
            a.src_in_cnt_24h::FLOAT AS src_in_cnt_24h,
            a.src_in_cnt_7d::FLOAT AS src_in_cnt_7d,
            ln(1.0 + greatest(a.src_in_amt_1h, 0.0))::FLOAT AS src_in_amt_1h,
            ln(1.0 + greatest(a.src_in_amt_24h, 0.0))::FLOAT AS src_in_amt_24h,
            ln(1.0 + greatest(a.src_in_amt_7d, 0.0))::FLOAT AS src_in_amt_7d,
            a.dst_out_cnt_1h::FLOAT AS dst_out_cnt_1h,
            a.dst_out_cnt_24h::FLOAT AS dst_out_cnt_24h,
            a.dst_out_cnt_7d::FLOAT AS dst_out_cnt_7d,
            ln(1.0 + greatest(a.dst_out_amt_24h, 0.0))::FLOAT AS dst_out_amt_24h,
            ln(1.0 + greatest(a.dst_out_amt_7d, 0.0))::FLOAT AS dst_out_amt_7d,
            -- Counterparties & pair familiarity
            p.pair_cnt_24h::FLOAT AS pair_cnt_24h,
            p.pair_cnt_7d::FLOAT AS pair_cnt_7d,
            (CASE WHEN p.pair_cnt_7d <= 1 THEN 1.0 ELSE 0.0 END)::FLOAT AS pair_is_new_7d,
            u1.src_unique_dst_1h::FLOAT AS src_unique_dst_1h,
            u2.src_unique_dst_24h::FLOAT AS src_unique_dst_24h,
            u3.src_unique_dst_7d::FLOAT AS src_unique_dst_7d,
            u4.dst_unique_src_1h::FLOAT AS dst_unique_src_1h,
            u5.dst_unique_src_24h::FLOAT AS dst_unique_src_24h,
            u6.dst_unique_src_7d::FLOAT AS dst_unique_src_7d,
            u5.src_unique_src_24h::FLOAT AS src_unique_src_24h,
            u2.dst_unique_dst_24h::FLOAT AS dst_unique_dst_24h,
            -- Fan-in / fan-out bursts
            (a.src_out_cnt_1h::DOUBLE / (a.src_out_cnt_24h::DOUBLE / 24.0 + 0.1))::FLOAT AS src_fanout_burst_1h_24h,
            (a.dst_in_cnt_1h::DOUBLE / (a.dst_in_cnt_24h::DOUBLE / 24.0 + 0.1))::FLOAT AS dst_fanin_burst_1h_24h,
            (u2.src_unique_dst_24h::DOUBLE / greatest(a.src_out_cnt_24h::DOUBLE, 1.0))::FLOAT AS src_out_unique_ratio_24h,
            (u5.dst_unique_src_24h::DOUBLE / greatest(a.dst_in_cnt_24h::DOUBLE, 1.0))::FLOAT AS dst_in_unique_ratio_24h,
            -- Round-trip & gather-scatter signals
            p.rev_pair_cnt_24h::FLOAT AS rev_pair_cnt_24h,
            p.rev_pair_cnt_7d::FLOAT AS rev_pair_cnt_7d,
            ln(1.0 + greatest(p.rev_pair_amt_24h, 0.0))::FLOAT AS rev_pair_amt_24h,
            (CASE WHEN p.rev_pair_last_ts IS NOT NULL THEN least((t.ts_epoch - p.rev_pair_last_ts)::DOUBLE / 3600.0, 168.0) ELSE 169.0 END)::FLOAT AS rev_pair_min_gap_h,
            (CASE WHEN p.rev_pair_amt_24h > 0 THEN least(t.amount_usd / (p.rev_pair_amt_24h + 1.0), 10.0) ELSE 0.0 END)::FLOAT AS rev_pair_amt_ratio,
            least(a.src_in_cnt_24h, a.src_out_cnt_24h)::FLOAT AS src_pass_through_cnt_24h,
            (u5.src_unique_src_24h * u2.src_unique_dst_24h)::FLOAT AS src_gather_scatter_24h,
            (u5.dst_unique_src_24h * u2.dst_unique_dst_24h)::FLOAT AS dst_gather_scatter_24h,
            (CASE WHEN a.src_in_amt_24h > 0 THEN least(t.amount_usd / (a.src_in_amt_24h + 1.0), 10.0) ELSE 0.0 END)::FLOAT AS src_in_to_out_amt_match_24h,
            -- Amount novelty (relative to sender/receiver 7d rolling average)
            (CASE WHEN a.src_out_cnt_7d > 1 THEN least(t.amount_usd / (greatest(a.src_out_amt_7d - t.amount_usd, 0.0) / (a.src_out_cnt_7d - 1.0) + 1.0), 50.0) ELSE 1.0 END)::FLOAT AS src_amt_vs_mean_7d,
            (CASE WHEN a.dst_in_cnt_7d > 1 THEN least(t.amount_usd / (greatest(a.dst_in_amt_7d - t.amount_usd, 0.0) / (a.dst_in_cnt_7d - 1.0) + 1.0), 50.0) ELSE 1.0 END)::FLOAT AS dst_amt_vs_mean_7d,
            (CASE WHEN a.src_out_cnt_7d > 1 THEN
                (t.log_amount_usd - (a.src_out_log_sum_7d / a.src_out_cnt_7d::DOUBLE))
                / (sqrt(greatest((a.src_out_log2_sum_7d / a.src_out_cnt_7d::DOUBLE) - power(a.src_out_log_sum_7d / a.src_out_cnt_7d::DOUBLE, 2), 0.0)) + 0.5)
             ELSE 0.0 END)::FLOAT AS src_amt_z_7d,
            -- Time since last tx (capped at 7d; -1 if no prior tx in 7d)
            (CASE WHEN a.src_same_ts_out > 1 THEN 0.0
                  WHEN a.src_prev_out_ts IS NOT NULL THEN least((t.ts_epoch - a.src_prev_out_ts)::DOUBLE, {MAX_GAP_SEC})
                  ELSE -1.0 END)::FLOAT AS src_sec_since_last_out,
            (CASE WHEN a.dst_same_ts_in > 1 THEN 0.0
                  WHEN a.dst_prev_in_ts IS NOT NULL THEN least((t.ts_epoch - a.dst_prev_in_ts)::DOUBLE, {MAX_GAP_SEC})
                  ELSE -1.0 END)::FLOAT AS dst_sec_since_last_in,
            (CASE WHEN a.src_latest_in_ts IS NOT NULL THEN least((t.ts_epoch - a.src_latest_in_ts)::DOUBLE, {MAX_GAP_SEC})
                  ELSE -1.0 END)::FLOAT AS src_sec_since_last_in,
            -- Rolling in/out ratios
            ((a.src_in_cnt_24h::DOUBLE + 0.5) / (a.src_out_cnt_24h::DOUBLE + 0.5))::FLOAT AS src_inout_cnt_ratio_24h,
            least((a.src_in_amt_24h + 1.0) / (a.src_out_amt_24h + 1.0), 1e9)::FLOAT AS src_inout_amt_ratio_24h,
            least((a.src_in_amt_7d + 1.0) / (a.src_out_amt_7d + 1.0), 1e9)::FLOAT AS src_inout_amt_ratio_7d,
            ((a.dst_in_cnt_24h::DOUBLE + 0.5) / (a.dst_out_cnt_24h::DOUBLE + 0.5))::FLOAT AS dst_inout_cnt_ratio_24h,
            least((a.dst_in_amt_24h + 1.0) / (a.dst_out_amt_24h + 1.0), 1e9)::FLOAT AS dst_inout_amt_ratio_24h
        FROM _tx_norm t
        JOIN _f_acc a USING (row_id)
        JOIN _f_pair p USING (row_id)
        JOIN _f_u1 u1 USING (row_id)
        JOIN _f_u2 u2 USING (row_id)
        JOIN _f_u3 u3 USING (row_id)
        JOIN _f_u4 u4 USING (row_id)
        JOIN _f_u5 u5 USING (row_id)
        JOIN _f_u6 u6 USING (row_id)
    """)

    for tmp in ("_tx_norm", "_f_acc", "_f_pair", "_f_u1", "_f_u2", "_f_u3", "_f_u4", "_f_u5", "_f_u6"):
        con.execute(f"DROP TABLE IF EXISTS {tmp}")


def compute_features_from_rows(
    rows: Sequence[tuple],
    con: duckdb.DuckDBPyConnection | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute leak-free features for an in-memory list of transaction tuples.

    Each tuple must be:
      (row_id, ts, from_bank, from_account, to_bank, to_account,
       amount_received, receiving_currency, amount_paid, payment_currency, payment_format)
    optionally followed by a 12th element, the row's local hour of day (0-23): `ts` is then the
    UTC time used for every window and gap, and only hour_of_day uses the local hour.

    Returns (row_ids: int64[N], X: float32[N, F]) ordered by row_id.
    """
    own_con = con is None
    if own_con:
        con = duckdb.connect(":memory:", config={"memory_limit": "256MB", "threads": 1})
    try:
        con.execute("""
            CREATE OR REPLACE TEMP TABLE _raw_tx_mem (
                row_id BIGINT,
                ts TIMESTAMP,
                from_bank VARCHAR,
                from_account VARCHAR,
                to_bank VARCHAR,
                to_account VARCHAR,
                amount_received DOUBLE,
                receiving_currency VARCHAR,
                amount_paid DOUBLE,
                payment_currency VARCHAR,
                payment_format VARCHAR,
                local_hour TINYINT
            )
        """)
        if rows:
            con.executemany(
                "INSERT INTO _raw_tx_mem VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [tuple(r) if len(r) == 12 else (*r, None) for r in rows],
            )
        materialize_features_table(con, "_raw_tx_mem", "_tx_feats_mem", hour_col="local_hour")
        res = con.execute("SELECT * FROM _tx_feats_mem ORDER BY row_id").fetchnumpy()
        row_ids = np.asarray(res["row_id"], dtype=np.int64)
        X = (
            np.column_stack([np.asarray(res[name], dtype=np.float32) for name in FEATURE_NAMES])
            if len(row_ids) > 0
            else np.empty((0, len(FEATURE_NAMES)), dtype=np.float32)
        )
        return row_ids, X
    finally:
        if own_con:
            con.close()
        else:
            con.execute("DROP TABLE IF EXISTS _raw_tx_mem")
            con.execute("DROP TABLE IF EXISTS _tx_feats_mem")
