-- Gold layer: multi-typology ensemble evaluation summary
SELECT
    typology,
    name,
    rule,
    CAST(alerts AS BIGINT) AS alerts,
    CAST(flagged_tx AS BIGINT) AS flagged_tx,
    CAST(true_pos AS BIGINT) AS true_pos,
    CAST(precision AS DOUBLE) AS precision,
    CAST(recall AS DOUBLE) AS recall,
    CAST(lift AS DOUBLE) AS lift,
    CAST(amount_usd_flagged AS DOUBLE) AS amount_usd_flagged,
    CAST(amount_usd_laundering AS DOUBLE) AS amount_usd_laundering,
    CAST(baseline_precision AS DOUBLE) AS baseline_precision,
    CAST(vs_baseline AS DOUBLE) AS vs_baseline
FROM read_parquet('{{ env_var("DBT_DATA_DIR", "../data/processed") }}/typology_summary.parquet')
