"""Reproducible data profile of the IBM AML HI-Small raw dataset vs processed artifacts.

Usage:
    set AML_RAW_DATA_DIR=C:/path/to/raw
    python scripts/profile_hi_small.py
    python scripts/profile_hi_small.py --raw-dir C:/path/to/raw --json-out profile.json

Never copies raw files into the repository. Uses DuckDB directly over the read-only raw CSVs
with explicit 11-column names (HI-Small_Trans.csv has two columns both named 'Account').
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import sys

import duckdb

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pipeline.config import RAW_COLUMNS, RAW_DATA_DIR_ENV, raw_file_paths  # noqa: E402


def parse_patterns_profile(path: Path) -> dict:
    """Parse HI-Small_Patterns.txt into attempt counts, tx line counts, and CYCLE hop breakdown."""
    attempts_by_type: Counter[str] = Counter()
    tx_lines_by_type: Counter[str] = Counter()
    distinct_tx_by_type: dict[str, set[str]] = defaultdict(set)
    all_distinct_tx: set[str] = set()
    cycle_by_desc: Counter[str] = Counter()
    cycle_tx_by_desc: Counter[str] = Counter()
    cycle_by_actual_hops: Counter[int] = Counter()
    malformed_headers: list[str] = []

    current_type: str | None = None
    current_desc: str = ""
    current_tx_count = 0
    total_attempts = 0
    total_tx_lines = 0

    with path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("BEGIN"):
                total_attempts += 1
                prefix = "BEGIN LAUNDERING ATTEMPT - "
                if not line.startswith(prefix):
                    malformed_headers.append(line)
                    head = line.split(":")
                else:
                    head = line[len(prefix):].split(":")
                current_type = head[0].strip()
                current_desc = head[1].strip() if len(head) > 1 else ""
                current_tx_count = 0
                attempts_by_type[current_type] += 1
                if current_type == "CYCLE":
                    cycle_by_desc[current_desc] += 1
            elif line.startswith("END"):
                if current_type == "CYCLE":
                    cycle_by_actual_hops[current_tx_count] += 1
                current_type = None
                current_desc = ""
                current_tx_count = 0
            else:
                if current_type is None:
                    continue
                total_tx_lines += 1
                current_tx_count += 1
                tx_lines_by_type[current_type] += 1
                distinct_tx_by_type[current_type].add(line)
                all_distinct_tx.add(line)
                if current_type == "CYCLE":
                    cycle_tx_by_desc[current_desc] += 1

    typologies = []
    for ptype, n_att in attempts_by_type.most_common():
        typologies.append({
            "pattern_type": ptype,
            "attempts": n_att,
            "tx_lines": tx_lines_by_type[ptype],
            "distinct_tx": len(distinct_tx_by_type[ptype]),
        })

    return {
        "total_attempts": total_attempts,
        "total_tx_lines": total_tx_lines,
        "distinct_tx_across_patterns": len(all_distinct_tx),
        "malformed_headers": malformed_headers,
        "by_typology": typologies,
        "cycle_by_desc": [
            {"pattern_desc": desc, "attempts": cnt, "tx_lines": cycle_tx_by_desc[desc]}
            for desc, cnt in sorted(cycle_by_desc.items())
        ],
        "cycle_by_actual_tx_count": [
            {"tx_count": k, "attempts": v} for k, v in sorted(cycle_by_actual_hops.items())
        ],
    }


def profile_raw(raw_dir: str | None, processed_dir: str) -> dict:
    paths = raw_file_paths(raw_dir)
    trans_path = Path(paths["transactions"])
    acc_path = Path(paths["accounts"])
    pat_path = Path(paths["patterns"])

    for label, p in [("transactions", trans_path), ("accounts", acc_path), ("patterns", pat_path)]:
        if not p.exists():
            raise FileNotFoundError(
                f"Missing raw {label} file: {p}. Set {RAW_DATA_DIR_ENV} or pass --raw-dir."
            )

    file_sizes = {
        p.name: {
            "bytes": p.stat().st_size,
            "mb_decimal": round(p.stat().st_size / 1e6, 2),
            "mib_binary": round(p.stat().st_size / (1024 ** 2), 2),
        }
        for p in (trans_path, acc_path, pat_path)
    }

    # Check raw CSV header explicitly to confirm duplicate 'Account' column names
    with trans_path.open("r", encoding="utf-8") as f:
        trans_raw_header = f.readline().strip().split(",")
    with acc_path.open("r", encoding="utf-8") as f:
        acc_raw_header = f.readline().strip().split(",")

    con = duckdb.connect(":memory:")
    t_sql = trans_path.as_posix().replace("'", "''")
    a_sql = acc_path.as_posix().replace("'", "''")
    col_list = ", ".join(f"'{c}'" for c in RAW_COLUMNS)

    con.execute(f"""
        CREATE VIEW raw_tx AS
        SELECT *
        FROM read_csv(
            '{t_sql}',
            header=true,
            names=[{col_list}],
            all_varchar=true,
            strict_mode=false
        )
    """)

    con.execute(f"""
        CREATE VIEW raw_acc AS
        SELECT *
        FROM read_csv('{a_sql}', header=true, all_varchar=true)
    """)

    con.execute("""
        CREATE VIEW typed_tx AS
        SELECT
            strptime("Timestamp", '%Y/%m/%d %H:%M') AS ts,
            "Timestamp" AS ts_raw,
            "From Bank" AS from_bank_raw,
            "From Account" AS from_acc_raw,
            "To Bank" AS to_bank_raw,
            "To Account" AS to_acc_raw,
            CAST(CAST("From Bank" AS BIGINT) AS VARCHAR) || '_' || "From Account" AS src,
            CAST(CAST("To Bank" AS BIGINT) AS VARCHAR) || '_' || "To Account" AS dst,
            "From Bank" || '_' || "From Account" AS src_raw_bank,
            "To Bank" || '_' || "To Account" AS dst_raw_bank,
            CAST("Amount Received" AS DOUBLE) AS amount_received,
            "Receiving Currency" AS currency_received,
            CAST("Amount Paid" AS DOUBLE) AS amount_paid,
            "Payment Currency" AS currency_paid,
            "Payment Format" AS payment_format,
            CAST("Is Laundering" AS INTEGER) AS label,
            hash(
                "Timestamp", "From Bank", "From Account", "To Bank", "To Account",
                "Amount Received", "Receiving Currency", "Amount Paid",
                "Payment Currency", "Payment Format", "Is Laundering"
            ) AS row_hash
        FROM raw_tx
    """)

    # Core raw stats
    summary_row = con.execute("""
        SELECT
            count(*) AS raw_rows,
            sum(label) AS raw_laundering,
            avg(label) AS raw_laundering_rate,
            min(ts) AS min_ts,
            max(ts) AS max_ts,
            count(DISTINCT strftime(ts, '%Y-%m-%d')) AS distinct_days,
            sum(CASE WHEN ts IS NULL OR amount_paid IS NULL OR amount_received IS NULL OR label IS NULL THEN 1 ELSE 0 END) AS bad_cast_rows,
            sum(CASE WHEN amount_paid <= 0 OR amount_received <= 0 THEN 1 ELSE 0 END) AS non_positive_amount_rows,
            sum(CASE WHEN src = dst THEN 1 ELSE 0 END) AS self_transfer_rows,
            sum(CASE WHEN src = dst AND label = 1 THEN 1 ELSE 0 END) AS self_transfer_laundering,
            sum(CASE WHEN currency_paid <> currency_received THEN 1 ELSE 0 END) AS cross_currency_rows
        FROM typed_tx
    """).fetchone()

    distinct_exact_rows = con.execute("""
        SELECT count(*) FROM (
            SELECT DISTINCT
                "Timestamp", "From Bank", "From Account", "To Bank", "To Account",
                "Amount Received", "Receiving Currency", "Amount Paid",
                "Payment Currency", "Payment Format", "Is Laundering"
            FROM raw_tx
        )
    """).fetchone()[0]

    # Banks and accounts in transactions
    tx_entity_stats = con.execute("""
        WITH banks_raw AS (
            SELECT from_bank_raw AS b FROM typed_tx
            UNION
            SELECT to_bank_raw AS b FROM typed_tx
        ),
        banks_norm AS (
            SELECT CAST(CAST(from_bank_raw AS BIGINT) AS VARCHAR) AS b FROM typed_tx
            UNION
            SELECT CAST(CAST(to_bank_raw AS BIGINT) AS VARCHAR) AS b FROM typed_tx
        ),
        accs_norm AS (
            SELECT src AS a FROM typed_tx
            UNION
            SELECT dst AS a FROM typed_tx
        ),
        accs_raw_num AS (
            SELECT from_acc_raw AS a FROM typed_tx
            UNION
            SELECT to_acc_raw AS a FROM typed_tx
        )
        SELECT
            (SELECT count(*) FROM banks_raw) AS distinct_banks_raw_str,
            (SELECT count(*) FROM banks_norm) AS distinct_banks_normalized,
            (SELECT count(*) FROM accs_norm) AS distinct_accounts_in_tx_normalized,
            (SELECT count(*) FROM accs_raw_num) AS distinct_account_numbers_without_bank
    """).fetchone()

    # Accounts table stats & leading-zero bank join comparison
    acc_stats = con.execute("""
        WITH acc_keys AS (
            SELECT
                "Bank ID" AS bank_id_raw,
                CAST(CAST("Bank ID" AS BIGINT) AS VARCHAR) AS bank_id_norm,
                "Bank Name" AS bank_name,
                "Account Number" AS acc_num,
                "Entity ID" AS entity_id,
                "Entity Name" AS entity_name,
                "Bank ID" || '_' || "Account Number" AS key_raw,
                CAST(CAST("Bank ID" AS BIGINT) AS VARCHAR) || '_' || "Account Number" AS key_norm
            FROM raw_acc
        ),
        tx_accs_raw AS (
            SELECT src_raw_bank AS k FROM typed_tx
            UNION
            SELECT dst_raw_bank AS k FROM typed_tx
        ),
        tx_accs_norm AS (
            SELECT src AS k FROM typed_tx
            UNION
            SELECT dst AS k FROM typed_tx
        )
        SELECT
            count(*) AS accounts_csv_rows,
            count(DISTINCT key_norm) AS distinct_accounts_norm,
            count(DISTINCT bank_id_norm) AS distinct_banks_in_accounts_csv,
            count(DISTINCT bank_name) AS distinct_bank_names,
            count(DISTINCT entity_id) AS distinct_entities,
            (SELECT count(*) FROM tx_accs_raw r JOIN (SELECT DISTINCT key_raw FROM acc_keys) a ON r.k = a.key_raw) AS tx_accounts_matched_without_norm,
            (SELECT count(*) FROM tx_accs_norm n JOIN (SELECT DISTINCT key_norm FROM acc_keys) a ON n.k = a.key_norm) AS tx_accounts_matched_with_norm,
            (SELECT count(*) FROM tx_accs_norm n LEFT JOIN (SELECT DISTINCT key_norm FROM acc_keys) a ON n.k = a.key_norm WHERE a.key_norm IS NULL) AS orphan_tx_accounts_with_norm
        FROM acc_keys
    """).fetchone()

    # Daily distribution
    daily_rows = [
        {"day": r[0], "transactions": int(r[1]), "laundering": int(r[2]), "laundering_rate": round(float(r[3]), 6)}
        for r in con.execute("""
            SELECT strftime(ts, '%Y-%m-%d') AS day, count(*), sum(label), avg(label)
            FROM typed_tx
            GROUP BY 1 ORDER BY 1
        """).fetchall()
    ]

    # Payment currencies
    pay_currencies = [
        {"currency": r[0], "transactions": int(r[1]), "laundering": int(r[2]), "laundering_rate": round(float(r[3]), 6)}
        for r in con.execute("""
            SELECT currency_paid, count(*), sum(label), avg(label)
            FROM typed_tx
            GROUP BY 1 ORDER BY 2 DESC
        """).fetchall()
    ]

    recv_currencies = [
        {"currency": r[0], "transactions": int(r[1]), "laundering": int(r[2]), "laundering_rate": round(float(r[3]), 6)}
        for r in con.execute("""
            SELECT currency_received, count(*), sum(label), avg(label)
            FROM typed_tx
            GROUP BY 1 ORDER BY 2 DESC
        """).fetchall()
    ]

    # Payment formats
    payment_formats = [
        {"payment_format": r[0], "transactions": int(r[1]), "laundering": int(r[2]), "laundering_rate": round(float(r[3]), 6)}
        for r in con.execute("""
            SELECT payment_format, count(*), sum(label), avg(label)
            FROM typed_tx
            GROUP BY 1 ORDER BY 2 DESC
        """).fetchall()
    ]

    # Recompute exact 6-layer cleaning funnel in DuckDB to compare with pipeline_meta.json
    con.execute("""
        CREATE TEMP TABLE clean_l5 AS
        SELECT DISTINCT
            "Timestamp", "From Bank", "From Account", "To Bank", "To Account",
            "Amount Received", "Receiving Currency", "Amount Paid",
            "Payment Currency", "Payment Format", "Is Laundering"
        FROM raw_tx
        WHERE CAST("Amount Paid" AS DOUBLE) > 0
          AND CAST("Amount Received" AS DOUBLE) > 0
          AND (CAST(CAST("From Bank" AS BIGINT) AS VARCHAR) || '_' || "From Account")
           <> (CAST(CAST("To Bank" AS BIGINT) AS VARCHAR) || '_' || "To Account")
    """)
    l5_stats = con.execute("""
        SELECT count(*), sum(CAST("Is Laundering" AS INTEGER)) FROM clean_l5
    """).fetchone()

    hub_stats = con.execute("""
        WITH edges AS (
            SELECT
                CAST(CAST("From Bank" AS BIGINT) AS VARCHAR) || '_' || "From Account" AS src,
                CAST(CAST("To Bank" AS BIGINT) AS VARCHAR) || '_' || "To Account" AS dst,
                CAST("Is Laundering" AS INTEGER) AS label,
                strptime("Timestamp", '%Y/%m/%d %H:%M') AS ts
            FROM clean_l5
        ),
        deg AS (
            SELECT acc, sum(o) AS out_deg, sum(i) AS in_deg
            FROM (
                SELECT src AS acc, 1 AS o, 0 AS i FROM edges
                UNION ALL
                SELECT dst AS acc, 0 AS o, 1 AS i FROM edges
            )
            GROUP BY acc
        ),
        hubs AS (SELECT acc, out_deg, in_deg FROM deg WHERE out_deg + in_deg > 1000),
        l6 AS (
            SELECT e.*
            FROM edges e
            LEFT JOIN hubs hs ON e.src = hs.acc
            LEFT JOIN hubs hd ON e.dst = hd.acc
            WHERE hs.acc IS NULL AND hd.acc IS NULL
        ),
        l6_accs AS (
            SELECT src AS acc FROM l6
            UNION
            SELECT dst AS acc FROM l6
        )
        SELECT
            (SELECT count(*) FROM hubs) AS n_hubs,
            (SELECT count(*) FROM l6) AS l6_rows,
            (SELECT sum(label) FROM l6) AS l6_laundering,
            (SELECT count(*) FROM l6_accs) AS l6_accounts,
            (SELECT min(ts) FROM l6) AS l6_min_ts,
            (SELECT max(ts) FROM l6) AS l6_max_ts
    """).fetchone()

    # Parse patterns file
    patterns_profile = parse_patterns_profile(pat_path)

    # Compare with processed artifacts
    proc = Path(processed_dir)
    processed_info: dict = {}
    meta_path = proc / "pipeline_meta.json"
    if meta_path.exists():
        processed_info["pipeline_meta"] = json.loads(meta_path.read_text(encoding="utf-8"))
    bench_path = proc / "benchmark.json"
    if bench_path.exists():
        processed_info["benchmark"] = json.loads(bench_path.read_text(encoding="utf-8"))

    parquet_counts = {}
    for pq in sorted(proc.glob("*.parquet")):
        n = con.execute(f"SELECT count(*) FROM read_parquet('{pq.as_posix()}')").fetchone()[0]
        parquet_counts[pq.name] = {
            "rows": int(n),
            "bytes": pq.stat().st_size,
        }
    processed_info["parquet_files"] = parquet_counts
    processed_info["total_parquet_mb"] = round(sum(v["bytes"] for v in parquet_counts.values()) / 1e6, 2)

    if (proc / "patterns.parquet").exists():
        pq_pat = con.execute(
            f"SELECT count(*), count(DISTINCT pattern_id), count(DISTINCT tx_id), sum(in_clean_data::INT) "
            f"FROM read_parquet('{(proc / 'patterns.parquet').as_posix()}')"
        ).fetchone()
        processed_info["patterns_parquet_summary"] = {
            "rows": int(pq_pat[0]),
            "distinct_pattern_ids": int(pq_pat[1]),
            "distinct_tx_ids": int(pq_pat[2]),
            "in_clean_data_rows": int(pq_pat[3]),
        }

    if (proc / "cycles.parquet").exists():
        pq_cyc = con.execute(
            f"SELECT count(*), sum(CASE WHEN max_gap_h <= 24 THEN 1 ELSE 0 END), "
            f"sum(CASE WHEN max_gap_h <= 24 AND hops = 2 THEN 1 ELSE 0 END), "
            f"sum(CASE WHEN max_gap_h <= 24 AND hops = 3 THEN 1 ELSE 0 END) "
            f"FROM read_parquet('{(proc / 'cycles.parquet').as_posix()}')"
        ).fetchone()
        processed_info["cycles_parquet_summary"] = {
            "total_72h": int(pq_cyc[0]),
            "total_24h": int(pq_cyc[1]),
            "cycles2_24h": int(pq_cyc[2]),
            "cycles3_24h": int(pq_cyc[3]),
        }

    if (proc / "payment_formats.parquet").exists():
        processed_info["payment_formats_parquet"] = [
            {"payment_format": r[0], "transactions": int(r[1]), "laundering": int(r[2])}
            for r in con.execute(
                f"SELECT payment_format, transactions, laundering FROM read_parquet('{(proc / 'payment_formats.parquet').as_posix()}') ORDER BY transactions DESC"
            ).fetchall()
        ]

    con.close()

    return {
        "raw_files": file_sizes,
        "headers": {
            "transactions_csv_header": trans_raw_header,
            "duplicate_account_columns": [c for c in set(trans_raw_header) if trans_raw_header.count(c) > 1],
            "accounts_csv_header": acc_raw_header,
        },
        "transactions_raw": {
            "rows": int(summary_row[0]),
            "exact_distinct_rows": int(distinct_exact_rows),
            "exact_duplicate_rows": int(summary_row[0]) - int(distinct_exact_rows),
            "laundering_rows": int(summary_row[1]),
            "laundering_rate": round(float(summary_row[2]), 8),
            "min_ts": str(summary_row[3]),
            "max_ts": str(summary_row[4]),
            "distinct_days": int(summary_row[5]),
            "bad_cast_rows": int(summary_row[6]),
            "non_positive_amount_rows": int(summary_row[7]),
            "self_transfer_rows": int(summary_row[8]),
            "self_transfer_laundering": int(summary_row[9]),
            "cross_currency_rows": int(summary_row[10]),
            "distinct_banks_raw_str": int(tx_entity_stats[0]),
            "distinct_banks_normalized": int(tx_entity_stats[1]),
            "distinct_accounts_normalized": int(tx_entity_stats[2]),
            "distinct_account_numbers_without_bank": int(tx_entity_stats[3]),
        },
        "cleaning_recomputed_duckdb": {
            "l5_rows": int(l5_stats[0]),
            "l5_laundering": int(l5_stats[1]),
            "n_hubs": int(hub_stats[0]),
            "l6_rows": int(hub_stats[1]),
            "l6_laundering": int(hub_stats[2]),
            "l6_accounts": int(hub_stats[3]),
            "l6_min_ts": str(hub_stats[4]),
            "l6_max_ts": str(hub_stats[5]),
        },
        "accounts_csv": {
            "rows": int(acc_stats[0]),
            "distinct_accounts_normalized": int(acc_stats[1]),
            "distinct_banks_normalized": int(acc_stats[2]),
            "distinct_bank_names": int(acc_stats[3]),
            "distinct_entities": int(acc_stats[4]),
            "tx_accounts_matched_without_bank_norm": int(acc_stats[5]),
            "tx_accounts_matched_with_bank_norm": int(acc_stats[6]),
            "orphan_tx_accounts_with_bank_norm": int(acc_stats[7]),
        },
        "daily_raw": daily_rows,
        "payment_currencies_raw": pay_currencies,
        "receiving_currencies_raw": recv_currencies,
        "payment_formats_raw": payment_formats,
        "patterns_txt": patterns_profile,
        "processed_artifacts": processed_info,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", default=None, help=f"Raw HI-Small directory (default: ${RAW_DATA_DIR_ENV} or data/raw)")
    parser.add_argument("--processed-dir", default=os.environ.get("DATA_DIR", "data/processed"))
    parser.add_argument("--json-out", default=None, help="Optional path to write full JSON profile")
    args = parser.parse_args()

    result = profile_raw(args.raw_dir, args.processed_dir)
    text = json.dumps(result, indent=2, default=str)
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"Wrote profile JSON to {out}")
    else:
        print(text)


if __name__ == "__main__":
    main()
