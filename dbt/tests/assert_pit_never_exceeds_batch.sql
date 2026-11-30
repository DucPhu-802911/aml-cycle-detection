-- Singular dbt test: point-in-time trailing 7d count must never exceed whole-period batch count
SELECT cycle_id, account_cycles_pit, account_cycles
FROM {{ ref('mart_cycles') }}
WHERE account_cycles_pit > account_cycles
