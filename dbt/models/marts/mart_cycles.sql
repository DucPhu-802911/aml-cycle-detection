-- Gold layer: cycle-level analytical mart with BOTH whole-period batch and point-in-time (trailing 7d closed cycles, end_ts <= t) risk scores
WITH steps AS (
    SELECT * FROM {{ ref('stg_cycle_edges') }}
),
pat AS (
    SELECT
        s.cycle_key,
        list_sort(list_distinct(list(p.pattern_type))) AS pattern_types
    FROM steps s
    JOIN read_parquet('{{ env_var("DBT_DATA_DIR", "../data/processed") }}/patterns.parquet') p
        USING (tx_id)
    GROUP BY s.cycle_key
),
agg AS (
    SELECT
        cycle_key,
        any_value(hops) AS hops,
        max(CASE WHEN step = 1 THEN src END) AS origin,
        list(src ORDER BY step) AS path,
        min(ts) AS start_ts,
        max(ts) AS end_ts,
        max(gap_h) AS max_gap_h,
        max(CASE WHEN step = 1 THEN amount_paid END) AS amount_out,
        max(CASE WHEN step = 1 THEN currency_paid END) AS currency_out,
        max(CASE WHEN step = 1 THEN amount_usd END) AS amount_usd,
        max(CASE WHEN step = hops THEN amount_received END) AS amount_back,
        max(CASE WHEN step = hops THEN currency_received END) AS currency_back,
        list_sort(list_distinct(list(payment_format))) AS payment_formats,
        count(DISTINCT currency_paid) AS n_currencies,
        sum(label) AS laundering_steps
    FROM steps
    GROUP BY cycle_key
),
base_cycles AS (
    SELECT
        printf('C%d-%05d', a.hops, row_number() OVER (PARTITION BY a.hops ORDER BY a.start_ts, a.cycle_key)) AS cycle_id,
        a.cycle_key,
        a.hops,
        a.origin,
        a.path,
        a.start_ts,
        a.end_ts,
        strftime(a.start_ts, '%Y-%m-%d') AS start_day,
        round(epoch(a.end_ts - a.start_ts) / 3600.0, 2) AS duration_h,
        round(a.max_gap_h, 2) AS max_gap_h,
        a.amount_out,
        a.currency_out,
        a.amount_usd,
        a.amount_back,
        a.currency_back,
        CASE WHEN a.currency_out = a.currency_back THEN round(a.amount_back / a.amount_out, 4) END AS return_ratio,
        a.payment_formats,
        a.n_currencies,
        a.laundering_steps,
        a.laundering_steps = a.hops AS is_laundering,
        coalesce(p.pattern_types, []) AS pattern_types
    FROM agg a
    LEFT JOIN pat p USING (cycle_key)
),
c24 AS (
    SELECT cycle_key, end_ts, unnest(path) AS acc
    FROM base_cycles
    WHERE max_gap_h <= 24
),
acc_batch AS (
    SELECT acc, count(DISTINCT cycle_key) AS n
    FROM c24
    GROUP BY acc
),
all_acc AS (
    SELECT cycle_key, end_ts, unnest(path) AS acc
    FROM base_cycles
),
member_batch AS (
    SELECT a.cycle_key, coalesce(max(b.n), 0) AS account_cycles_batch
    FROM all_acc a
    LEFT JOIN acc_batch b USING (acc)
    GROUP BY a.cycle_key
),
pit_counts AS (
    SELECT a.cycle_key, a.acc, count(DISTINCT b.cycle_key) AS n_pit
    FROM all_acc a
    LEFT JOIN c24 b
      ON b.acc = a.acc
     AND b.end_ts <= a.end_ts
     AND b.end_ts >= a.end_ts - INTERVAL 7 DAYS
    GROUP BY a.cycle_key, a.acc
),
member_pit AS (
    SELECT cycle_key, coalesce(max(n_pit), 0) AS account_cycles_pit
    FROM pit_counts
    GROUP BY cycle_key
),
scored AS (
    SELECT
        c.*,
        mb.account_cycles_batch,
        mp.account_cycles_pit,
        CASE WHEN mb.account_cycles_batch >= 4 THEN 45 ELSE 0 END AS pts_repeat_batch,
        CASE WHEN mp.account_cycles_pit >= 4 THEN 45 ELSE 0 END AS pts_repeat_pit,
        CASE WHEN list_contains(c.payment_formats, 'ACH') THEN 30 ELSE 0 END AS pts_ach,
        CASE WHEN c.hops = 3 THEN 15 ELSE 0 END AS pts_three_hops,
        CASE WHEN c.duration_h < 8 THEN 10 ELSE 0 END AS pts_fast
    FROM base_cycles c
    JOIN member_batch mb USING (cycle_key)
    JOIN member_pit mp USING (cycle_key)
)
SELECT
    * EXCLUDE (laundering_steps, is_laundering, pattern_types),
    pts_repeat_batch + pts_ach + pts_three_hops + pts_fast AS risk_score_batch,
    pts_repeat_pit + pts_ach + pts_three_hops + pts_fast AS risk_score_pit,
    laundering_steps,
    is_laundering,
    pattern_types
FROM scored
ORDER BY start_ts
