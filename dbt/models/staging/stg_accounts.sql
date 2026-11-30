-- Silver layer: account directory & degree statistics for cycle participants
SELECT
    account,
    bank_name,
    entity_id,
    entity_name,
    COALESCE(CAST(out_degree AS BIGINT), 0) AS out_degree,
    COALESCE(CAST(in_degree AS BIGINT), 0) AS in_degree
FROM read_parquet('{{ env_var("DBT_DATA_DIR", "../data/processed") }}/accounts.parquet')
