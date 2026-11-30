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
        CAST(amount_paid AS DOUBLE) * CASE currency_paid
            WHEN 'US Dollar' THEN 1.0
            WHEN 'Euro' THEN 1.1718
            WHEN 'UK Pound' THEN 1.2917
            WHEN 'Swiss Franc' THEN 1.0929
            WHEN 'Canadian Dollar' THEN 0.7580
            WHEN 'Australian Dollar' THEN 0.7078
            WHEN 'Shekel' THEN 0.2961
            WHEN 'Saudi Riyal' THEN 0.2666
            WHEN 'Brazil Real' THEN 0.1771
            WHEN 'Yuan' THEN 0.1493
            WHEN 'Mexican Peso' THEN 0.0473
            WHEN 'Rupee' THEN 0.0136
            WHEN 'Ruble' THEN 0.0129
            WHEN 'Yen' THEN 0.0095
            WHEN 'Bitcoin' THEN 11881.62
            ELSE 1.0
        END,
        2
    ) AS amount_usd,
    CAST(amount_received AS DOUBLE) AS amount_received,
    currency_received,
    payment_format,
    CAST(gap_h AS DOUBLE) AS gap_h,
    CAST(label AS INTEGER) AS label
FROM read_parquet('{{ env_var("DBT_DATA_DIR", "../data/processed") }}/cycle_edges.parquet')
