-- Silver layer: cleaned cycle step edges produced by the PySpark batch job
SELECT
    cycle_key,
    CAST(hops AS INTEGER) AS hops,
    CAST(step AS INTEGER) AS step,
    tx_id,
    src,
    dst,
    CAST(ts AS TIMESTAMP) AS ts,
    CAST(amount_paid AS DOUBLE) AS amount_paid,
    currency_paid,
    ROUND(
        CAST(amount_paid AS DOUBLE) * {{ fx_rate_to_usd('currency_paid') }},
        2
    ) AS amount_usd,
    CAST(amount_received AS DOUBLE) AS amount_received,
    currency_received,
    payment_format,
    CAST(gap_h AS DOUBLE) AS gap_h,
    CAST(label AS INTEGER) AS label
FROM read_parquet('{{ env_var("DBT_DATA_DIR", "../data/processed") }}/cycle_edges.parquet')
