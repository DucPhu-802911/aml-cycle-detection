-- Silver layer: multi-typology alerts (Fan-Out & Gather-Scatter Pass-Through)
SELECT
    alert_id,
    typology,
    account,
    day,
    CAST(in_peers AS BIGINT) AS in_peers,
    CAST(out_peers AS BIGINT) AS out_peers,
    CAST(tx_count AS BIGINT) AS tx_count,
    CAST(amount_usd AS DOUBLE) AS amount_usd,
    CAST(start_ts AS TIMESTAMP) AS start_ts,
    CAST(end_ts AS TIMESTAMP) AS end_ts,
    CAST(laundering_tx AS BIGINT) AS laundering_tx,
    CAST(is_laundering AS BOOLEAN) AS is_laundering,
    CAST(precision_tx AS DOUBLE) AS precision_tx
FROM read_parquet('{{ env_var("DBT_DATA_DIR", "../data/processed") }}/typology_alerts.parquet')
