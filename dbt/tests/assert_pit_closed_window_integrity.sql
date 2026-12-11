-- Singular dbt test: independently recompute PIT closed-cycle repeat counts and risk_score_pit
-- directly from Silver stg_cycle_edges using ONLY cycles closed at or before a cycle's end_ts
-- within the trailing 7-day window (b.end_ts <= a.end_ts AND b.end_ts >= a.end_ts - INTERVAL 7 DAYS).
-- Fails if any mart_cycles row leaks future closures (e.g., counted by start_ts), violates end_ts >= start_ts,
-- or drifts from the 4-rule scoring formula.
WITH edge_cycles AS (
    SELECT
        cycle_key,
        any_value(hops) AS hops,
        list(src ORDER BY step) AS path,
        min(ts) AS start_ts,
        max(ts) AS end_ts,
        round(epoch(max(ts) - min(ts)) / 3600.0, 2) AS duration_h,
        round(max(gap_h), 2) AS max_gap_h,
        list_sort(list_distinct(list(payment_format))) AS payment_formats
    FROM {{ ref('stg_cycle_edges') }}
    GROUP BY cycle_key
),
closed_24h AS (
    SELECT cycle_key, end_ts, unnest(path) AS acc
    FROM edge_cycles
    WHERE max_gap_h <= 24
),
all_members AS (
    SELECT cycle_key, end_ts, unnest(path) AS acc
    FROM edge_cycles
),
expected_pit_per_acc AS (
    SELECT
        a.cycle_key,
        a.acc,
        count(DISTINCT b.cycle_key) AS expected_n_pit
    FROM all_members a
    LEFT JOIN closed_24h b
      ON b.acc = a.acc
     AND b.end_ts <= a.end_ts
     AND b.end_ts >= a.end_ts - INTERVAL 7 DAYS
    GROUP BY a.cycle_key, a.acc
),
expected AS (
    SELECT
        e.cycle_key,
        e.start_ts,
        e.end_ts,
        coalesce(max(p.expected_n_pit), 0) AS expected_account_cycles_pit,
        (CASE WHEN coalesce(max(p.expected_n_pit), 0) >= 4 THEN 45 ELSE 0 END)
        + (CASE WHEN list_contains(e.payment_formats, 'ACH') THEN 30 ELSE 0 END)
        + (CASE WHEN e.hops = 3 THEN 15 ELSE 0 END)
        + (CASE WHEN e.duration_h < 8 THEN 10 ELSE 0 END) AS expected_risk_score_pit
    FROM edge_cycles e
    LEFT JOIN expected_pit_per_acc p USING (cycle_key)
    GROUP BY e.cycle_key, e.start_ts, e.end_ts, e.payment_formats, e.hops, e.duration_h
)
SELECT
    m.cycle_id,
    m.cycle_key,
    m.start_ts,
    m.end_ts,
    m.account_cycles_pit,
    x.expected_account_cycles_pit,
    m.risk_score_pit,
    x.expected_risk_score_pit
FROM {{ ref('mart_cycles') }} m
JOIN expected x USING (cycle_key)
WHERE m.end_ts < m.start_ts
   OR m.account_cycles_pit <> x.expected_account_cycles_pit
   OR m.risk_score_pit <> x.expected_risk_score_pit
