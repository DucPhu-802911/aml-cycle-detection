"""Detection quality evaluation for A3:
  1. Exact matching against CYCLE attempts in HI-Small_Patterns.txt (all 54 and 2-3 hop subset)
  2. Breakdown across all 8 pattern typologies in HI-Small_Patterns.txt + unpatterned laundering
  3. Transaction-level & cycle-level precision, recall, F1 against Is Laundering labels
  4. Chronological 60%/40% time-based split (thresholds selected strictly on train, reported on test):
     - Primary: all 18 calendar days (first 11 days = 61.1% train, last 7 days = 38.9% test)
     - Secondary (active-period sensitivity): 10 active days (first 6 days = 60% train, last 4 days = 40% test)

Usage:
    python scripts/evaluate_detection.py --raw-dir C:/path/to/raw
    python scripts/evaluate_detection.py  # uses AML_RAW_DATA_DIR env var

Writes data/processed/evaluation.json.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
import sys

import duckdb

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pipeline.config import RAW_DATA_DIR_ENV, raw_file_paths  # noqa: E402

CANDIDATE_WINDOWS = [1, 2, 3, 4, 6, 8, 10, 12, 16, 20, 24, 30, 36, 42, 48, 54, 60, 66, 72]
CANDIDATE_SCORE_THRESHOLDS = [0, 10, 15, 25, 30, 40, 45, 55, 60, 70, 75, 85, 90, 100]


def prf(tp: int, predicted: int, actual: int) -> dict:
    prec = tp / predicted if predicted > 0 else 0.0
    rec = tp / actual if actual > 0 else 0.0
    f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    return {
        "tp": int(tp),
        "predicted": int(predicted),
        "actual": int(actual),
        "precision": round(prec, 6),
        "recall": round(rec, 6),
        "f1": round(f1, 6),
    }


def parse_patterns_with_timestamps(path: Path) -> dict[int, dict]:
    """Parse HI-Small_Patterns.txt with exact pattern_id matching pipeline/patterns.py
    and compute each attempt's start_ts, end_ts, end_day, max_gap_h, and n_tx."""
    attempts: dict[int, dict] = {}
    pid = -1
    with path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("BEGIN"):
                pid += 1
                head = line.replace("BEGIN LAUNDERING ATTEMPT - ", "").split(":")
                ptype = head[0].strip()
                desc = head[1].strip() if len(head) > 1 else ""
                attempts[pid] = {
                    "pattern_id": pid,
                    "pattern_type": ptype,
                    "pattern_desc": desc,
                    "timestamps": [],
                }
            elif not line.startswith("END"):
                ts_str = line.split(",")[0].strip()
                attempts[pid]["timestamps"].append(datetime.strptime(ts_str, "%Y/%m/%d %H:%M"))

    for att in attempts.values():
        ts_sorted = sorted(att["timestamps"])
        att["n_tx"] = len(ts_sorted)
        att["start_ts"] = ts_sorted[0].strftime("%Y-%m-%d %H:%M") if ts_sorted else None
        att["end_ts"] = ts_sorted[-1].strftime("%Y-%m-%d %H:%M") if ts_sorted else None
        att["end_day"] = ts_sorted[-1].strftime("%Y-%m-%d") if ts_sorted else None
        if len(ts_sorted) >= 2:
            gaps = [(ts_sorted[i] - ts_sorted[i - 1]).total_seconds() / 3600.0 for i in range(1, len(ts_sorted))]
            att["max_gap_h"] = round(max(gaps), 2)
        else:
            att["max_gap_h"] = 0.0
        del att["timestamps"]
    return attempts


def evaluate(processed_dir: Path, raw_dir: str | None) -> dict:
    paths = raw_file_paths(raw_dir)
    pat_txt_path = Path(paths["patterns"])
    if not pat_txt_path.exists():
        raise FileNotFoundError(
            f"Missing raw patterns file: {pat_txt_path}. Set {RAW_DATA_DIR_ENV} or pass --raw-dir."
        )

    attempt_meta = parse_patterns_with_timestamps(pat_txt_path)

    con = duckdb.connect(":memory:")
    d = processed_dir.as_posix().replace("'", "''")
    con.execute(f"CREATE TABLE cycles AS SELECT * FROM read_parquet('{d}/cycles.parquet')")
    con.execute(f"CREATE TABLE cycle_edges AS SELECT * FROM read_parquet('{d}/cycle_edges.parquet')")
    con.execute(f"CREATE TABLE patterns AS SELECT * FROM read_parquet('{d}/patterns.parquet')")
    con.execute(f"CREATE TABLE daily AS SELECT * FROM read_parquet('{d}/daily.parquet')")
    meta = json.loads((processed_dir / "pipeline_meta.json").read_text(encoding="utf-8"))

    # Load pattern -> tx_id mapping
    pat_rows = con.execute(
        "SELECT pattern_id, pattern_type, pattern_desc, tx_id, in_clean_data FROM patterns"
    ).fetchall()
    attempt_txs: dict[int, set[int]] = defaultdict(set)
    attempt_clean_txs: dict[int, set[int]] = defaultdict(set)
    typology_txs_all: dict[str, set[int]] = defaultdict(set)
    typology_txs_clean: dict[str, set[int]] = defaultdict(set)
    all_pattern_tx_clean: set[int] = set()

    for pid, ptype, pdesc, tx_id, in_clean in pat_rows:
        attempt_txs[pid].add(tx_id)
        typology_txs_all[ptype].add(tx_id)
        if in_clean:
            attempt_clean_txs[pid].add(tx_id)
            typology_txs_clean[ptype].add(tx_id)
            all_pattern_tx_clean.add(tx_id)

    # Exact canonical key for every pattern attempt: sorted tx_ids joined by '-'
    attempt_exact_key: dict[int, str] = {
        pid: "-".join(str(x) for x in sorted(txs)) for pid, txs in attempt_txs.items()
    }

    # Load cycles and their transaction sets
    cycle_rows = con.execute("""
        SELECT cycle_id, cycle_key, hops, start_ts, end_ts,
               strftime(end_ts, '%Y-%m-%d') AS end_day,
               start_day, max_gap_h, risk_score_pit, risk_score_batch,
               laundering_steps, is_laundering
        FROM cycles
    """).fetchall()
    cycles_info = [
        {
            "cycle_id": r[0],
            "cycle_key": r[1],
            "hops": int(r[2]),
            "start_ts": str(r[3]),
            "end_ts": str(r[4]),
            "end_day": r[5],
            "start_day": r[6],
            "max_gap_h": float(r[7]),
            "risk_score_pit": int(r[8]),
            "risk_score_batch": int(r[9]),
            "laundering_steps": int(r[10]),
            "is_laundering": bool(r[11]),
        }
        for r in cycle_rows
    ]

    ce_rows = con.execute(
        "SELECT cycle_key, tx_id, label, substr(ts, 1, 10) AS tx_day FROM cycle_edges"
    ).fetchall()
    cycle_txs: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    for ckey, tx_id, label, tx_day in ce_rows:
        cycle_txs[ckey].append((int(tx_id), int(label), tx_day))

    # Daily totals (clean data)
    daily_map = {
        r[0]: {"transactions": int(r[1]), "laundering": int(r[2])}
        for r in con.execute("SELECT day, transactions, laundering FROM daily ORDER BY day").fetchall()
    }
    all_days = sorted(daily_map.keys())
    clean_total_tx = sum(v["transactions"] for v in daily_map.values())
    clean_total_laundering = sum(v["laundering"] for v in daily_map.values())
    raw_total_laundering = int(meta["funnel"][0]["laundering"])

    def eval_window(window_h: float, allowed_days: set[str] | None = None, min_pit_score: int = 0) -> dict:
        """Evaluate detected cycles with max_gap_h <= window_h and risk_score_pit >= min_pit_score.
        If allowed_days is provided, restrict cycles to end_day in allowed_days, patterns to
        end_day in allowed_days, and transaction denominators to tx_day in allowed_days."""
        sel_cycles = [
            c for c in cycles_info
            if c["max_gap_h"] <= window_h
            and c["risk_score_pit"] >= min_pit_score
            and (allowed_days is None or c["end_day"] in allowed_days)
        ]
        sel_keys = {c["cycle_key"] for c in sel_cycles}

        # Flagged unique transactions from selected cycles
        # For time-split tx-level metrics, attribute flagged tx whose day is in allowed_days
        # (and also track all flagged tx belonging to cycles closing in allowed_days)
        flagged_tx_label: dict[int, int] = {}
        flagged_tx_in_split_days: dict[int, int] = {}
        for c in sel_cycles:
            for tx_id, label, tx_day in cycle_txs[c["cycle_key"]]:
                flagged_tx_label[tx_id] = label
                if allowed_days is None or tx_day in allowed_days:
                    flagged_tx_in_split_days[tx_id] = label

        flagged_tx_ids = set(flagged_tx_label.keys())

        # Denominator of clean laundering tx in scope
        if allowed_days is None:
            actual_clean_laund = clean_total_laundering
            actual_clean_tx = clean_total_tx
        else:
            actual_clean_laund = sum(daily_map[d]["laundering"] for d in allowed_days if d in daily_map)
            actual_clean_tx = sum(daily_map[d]["transactions"] for d in allowed_days if d in daily_map)

        # Transaction-level vs Is Laundering (clean denominator)
        tx_tp = sum(flagged_tx_in_split_days.values())
        tx_pred = len(flagged_tx_in_split_days)
        tx_vs_clean_laund = prf(tx_tp, tx_pred, actual_clean_laund)

        # Cycle-level vs Is Laundering
        n_cycles = len(sel_cycles)
        n_all_laund = sum(1 for c in sel_cycles if c["is_laundering"])
        n_any_laund = sum(1 for c in sel_cycles if c["laundering_steps"] > 0)
        by_hops = {}
        for h in (2, 3):
            sub = [c for c in sel_cycles if c["hops"] == h]
            sub_tx: dict[int, int] = {}
            for c in sub:
                for tx_id, label, tx_day in cycle_txs[c["cycle_key"]]:
                    if allowed_days is None or tx_day in allowed_days:
                        sub_tx[tx_id] = label
            by_hops[f"{h}_hop"] = {
                "cycles": len(sub),
                "all_steps_laundering_cycles": sum(1 for c in sub if c["is_laundering"]),
                "any_step_laundering_cycles": sum(1 for c in sub if c["laundering_steps"] > 0),
                "cycle_precision_all_steps": round(
                    sum(1 for c in sub if c["is_laundering"]) / len(sub), 6
                ) if sub else 0.0,
                "tx_vs_clean_laundering": prf(sum(sub_tx.values()), len(sub_tx), actual_clean_laund),
            }

        # Filter attempts in scope
        scope_attempts = {
            pid: att for pid, att in attempt_meta.items()
            if allowed_days is None or att["end_day"] in allowed_days
        }

        # 1. CYCLE attempts evaluation (all CYCLE and 2-3 hop CYCLE subset)
        cycle_attempts_all = [pid for pid, a in scope_attempts.items() if a["pattern_type"] == "CYCLE"]
        cycle_attempts_2_3 = [
            pid for pid in cycle_attempts_all if scope_attempts[pid]["pattern_desc"] in ("Max 2 hops", "Max 3 hops")
        ]

        exact_matched_all = [pid for pid in cycle_attempts_all if attempt_exact_key[pid] in sel_keys]
        exact_matched_2_3 = [pid for pid in cycle_attempts_2_3 if attempt_exact_key[pid] in sel_keys]
        overlap_matched_all = [pid for pid in cycle_attempts_all if bool(attempt_txs[pid] & flagged_tx_ids)]
        overlap_matched_2_3 = [pid for pid in cycle_attempts_2_3 if bool(attempt_txs[pid] & flagged_tx_ids)]

        # 2. Per-pattern typology breakdown (all 8 typologies)
        by_pattern = {}
        all_types = sorted({a["pattern_type"] for a in attempt_meta.values()})
        for ptype in all_types:
            pids = [pid for pid, a in scope_attempts.items() if a["pattern_type"] == ptype]
            exact_hits = [pid for pid in pids if attempt_exact_key[pid] in sel_keys]
            overlap_hits = [pid for pid in pids if bool(attempt_txs[pid] & flagged_tx_ids)]
            # Cycles touching at least one tx of this pattern type
            ptype_tx_set = set().union(*(attempt_txs[pid] for pid in pids)) if pids else set()
            ptype_clean_tx_set = set().union(*(attempt_clean_txs[pid] for pid in pids)) if pids else set()
            tx_hits = flagged_tx_ids & ptype_clean_tx_set
            cycles_touching = sum(
                1 for c in sel_cycles
                if any(tx_id in ptype_tx_set for tx_id, _, _ in cycle_txs[c["cycle_key"]])
            )
            by_pattern[ptype] = {
                "attempts_total": len(pids),
                "attempts_exact_match": prf(len(exact_hits), n_cycles, len(pids)),
                "attempts_overlap_match": {
                    "matched_attempts": len(overlap_hits),
                    "total_attempts": len(pids),
                    "attempt_recall": round(len(overlap_hits) / len(pids), 6) if pids else 0.0,
                    "cycles_touching_pattern": cycles_touching,
                },
                "tx_level_vs_pattern_clean_tx": prf(len(tx_hits), len(flagged_tx_ids), len(ptype_clean_tx_set)),
            }

        # Unpatterned laundering transactions (Is Laundering=1 but not in HI-Small_Patterns.txt)
        flagged_laund_ids = {tx_id for tx_id, lbl in flagged_tx_label.items() if lbl == 1}
        flagged_in_any_pattern = flagged_laund_ids & all_pattern_tx_clean
        flagged_unpatterned = flagged_laund_ids - all_pattern_tx_clean

        out = {
            "window_hours": window_h,
            "min_pit_score": min_pit_score,
            "scope_clean_transactions": actual_clean_tx,
            "scope_clean_laundering": actual_clean_laund,
            "detected_cycles": n_cycles,
            "all_steps_laundering_cycles": n_all_laund,
            "any_step_laundering_cycles": n_any_laund,
            "cycle_precision_all_steps": round(n_all_laund / n_cycles, 6) if n_cycles else 0.0,
            "cycle_precision_any_step": round(n_any_laund / n_cycles, 6) if n_cycles else 0.0,
            "tx_vs_clean_laundering": tx_vs_clean_laund,
            "flagged_laundering_tx_in_patterns_txt": len(flagged_in_any_pattern),
            "flagged_laundering_tx_unpatterned": len(flagged_unpatterned),
            "by_hops": by_hops,
            "vs_cycle_attempts_all_54": {
                "exact_tx_set_match": prf(len(exact_matched_all), n_cycles, len(cycle_attempts_all)),
                "any_tx_overlap_match": {
                    "matched_attempts": len(overlap_matched_all),
                    "total_attempts": len(cycle_attempts_all),
                    "attempt_recall": round(len(overlap_matched_all) / len(cycle_attempts_all), 6) if cycle_attempts_all else 0.0,
                },
            },
            "vs_cycle_attempts_2_3_hops": {
                "exact_tx_set_match": prf(len(exact_matched_2_3), n_cycles, len(cycle_attempts_2_3)),
                "any_tx_overlap_match": {
                    "matched_attempts": len(overlap_matched_2_3),
                    "total_attempts": len(cycle_attempts_2_3),
                    "attempt_recall": round(len(overlap_matched_2_3) / len(cycle_attempts_2_3), 6) if cycle_attempts_2_3 else 0.0,
                },
            },
            "by_pattern": by_pattern,
        }
        if allowed_days is None:
            out["tx_vs_raw_laundering"] = prf(tx_tp, tx_pred, raw_total_laundering)
        return out

    # Full-dataset evaluations at default 24h and max 72h
    full_24h = eval_window(24)
    full_72h = eval_window(72)

    # Time-based split helper
    def run_time_split(name: str, days_list: list[str], train_n: int) -> dict:
        train_days = days_list[:train_n]
        test_days = days_list[train_n:]
        train_set, test_set = set(train_days), set(test_days)

        # 1. Tune step-gap window W on train split to maximize tx-level F1 vs Is Laundering
        window_sweep_train = []
        for w in CANDIDATE_WINDOWS:
            ev = eval_window(w, allowed_days=train_set, min_pit_score=0)
            window_sweep_train.append({
                "window_hours": w,
                "detected_cycles": ev["detected_cycles"],
                "tx_f1": ev["tx_vs_clean_laundering"]["f1"],
                "tx_precision": ev["tx_vs_clean_laundering"]["precision"],
                "tx_recall": ev["tx_vs_clean_laundering"]["recall"],
                "cycle_exact_f1": ev["vs_cycle_attempts_all_54"]["exact_tx_set_match"]["f1"],
            })
        best_w_tx = max(window_sweep_train, key=lambda r: (r["tx_f1"], r["tx_precision"]))["window_hours"]
        best_w_cycle = max(window_sweep_train, key=lambda r: (r["cycle_exact_f1"], -r["window_hours"]))["window_hours"]

        # 2. Tune PIT risk score cutoff tau on train split (at W=24h and at W=best_w_tx)
        # Maximize cycle-level F1 (treating all-steps-laundering cycles at W as positives in pool)
        # AND separately maximize tx-level F1 vs Is Laundering!
        def tune_score_threshold(w: float) -> dict:
            train_all_laund_cycles = sum(
                1 for c in cycles_info if c["max_gap_h"] <= w and c["end_day"] in train_set and c["is_laundering"]
            )
            test_all_laund_cycles = sum(
                1 for c in cycles_info if c["max_gap_h"] <= w and c["end_day"] in test_set and c["is_laundering"]
            )
            sweep = []
            for tau in CANDIDATE_SCORE_THRESHOLDS:
                ev_tr = eval_window(w, allowed_days=train_set, min_pit_score=tau)
                cyc_prf = prf(ev_tr["all_steps_laundering_cycles"], ev_tr["detected_cycles"], train_all_laund_cycles)
                sweep.append({
                    "min_pit_score": tau,
                    "train_cycle_prf": cyc_prf,
                    "train_tx_prf": ev_tr["tx_vs_clean_laundering"],
                })
            best_tau_cycle = max(sweep, key=lambda r: (r["train_cycle_prf"]["f1"], r["train_cycle_prf"]["precision"]))["min_pit_score"]
            best_tau_tx = max(sweep, key=lambda r: (r["train_tx_prf"]["f1"], r["train_tx_prf"]["precision"]))["min_pit_score"]

            ev_test_cyc = eval_window(w, allowed_days=test_set, min_pit_score=best_tau_cycle)
            ev_test_tx = eval_window(w, allowed_days=test_set, min_pit_score=best_tau_tx)
            ev_test_high75 = eval_window(w, allowed_days=test_set, min_pit_score=75)

            return {
                "window_hours": w,
                "train_laundering_cycles_in_pool": train_all_laund_cycles,
                "test_laundering_cycles_in_pool": test_all_laund_cycles,
                "chosen_min_pit_score_for_cycle_f1": best_tau_cycle,
                "train_at_chosen_cycle_tau": next(r for r in sweep if r["min_pit_score"] == best_tau_cycle),
                "test_at_chosen_cycle_tau": {
                    "cycle_prf_within_pool": prf(
                        ev_test_cyc["all_steps_laundering_cycles"],
                        ev_test_cyc["detected_cycles"],
                        test_all_laund_cycles,
                    ),
                    "tx_vs_clean_laundering": ev_test_cyc["tx_vs_clean_laundering"],
                    "vs_cycle_attempts_all": ev_test_cyc["vs_cycle_attempts_all_54"]["exact_tx_set_match"],
                },
                "chosen_min_pit_score_for_tx_f1": best_tau_tx,
                "test_at_chosen_tx_tau": {
                    "cycle_prf_within_pool": prf(
                        ev_test_tx["all_steps_laundering_cycles"],
                        ev_test_tx["detected_cycles"],
                        test_all_laund_cycles,
                    ),
                    "tx_vs_clean_laundering": ev_test_tx["tx_vs_clean_laundering"],
                    "vs_cycle_attempts_all": ev_test_tx["vs_cycle_attempts_all_54"]["exact_tx_set_match"],
                },
                "test_at_fixed_high_band_75": {
                    "cycle_prf_within_pool": prf(
                        ev_test_high75["all_steps_laundering_cycles"],
                        ev_test_high75["detected_cycles"],
                        test_all_laund_cycles,
                    ),
                    "tx_vs_clean_laundering": ev_test_high75["tx_vs_clean_laundering"],
                },
            }

        return {
            "split_name": name,
            "train_days": train_days,
            "test_days": test_days,
            "train_day_fraction": round(len(train_days) / len(days_list), 4),
            "test_day_fraction": round(len(test_days) / len(days_list), 4),
            "train_clean_transactions": sum(daily_map[d]["transactions"] for d in train_days),
            "train_clean_laundering": sum(daily_map[d]["laundering"] for d in train_days),
            "test_clean_transactions": sum(daily_map[d]["transactions"] for d in test_days),
            "test_clean_laundering": sum(daily_map[d]["laundering"] for d in test_days),
            "window_tuning_on_train": {
                "chosen_window_hours_by_tx_f1": best_w_tx,
                "chosen_window_hours_by_cycle_exact_f1": best_w_cycle,
                "train_sweep_sample": [r for r in window_sweep_train if r["window_hours"] in (1, 4, 6, 12, 24, 48, 72) or r["window_hours"] in (best_w_tx, best_w_cycle)],
            },
            "test_evaluation_at_chosen_tx_window": eval_window(best_w_tx, allowed_days=test_set, min_pit_score=0),
            "test_evaluation_at_chosen_cycle_window": eval_window(best_w_cycle, allowed_days=test_set, min_pit_score=0),
            "test_evaluation_at_fixed_24h": eval_window(24, allowed_days=test_set, min_pit_score=0),
            "pit_score_threshold_tuning_at_24h": tune_score_threshold(24),
            "pit_score_threshold_tuning_at_chosen_tx_window": tune_score_threshold(best_w_tx),
        }

    # Primary: 60/40 split across all 18 calendar days (round(18 * 0.6) = 11 train days, 7 test days)
    split_all_18_days = run_time_split("all_18_calendar_days_60_40", all_days, train_n=11)
    # Sensitivity: 60/40 split across the 10 active simulation days (2022-09-01..2022-09-10: 6 train, 4 test)
    active_days = [d for d in all_days if daily_map[d]["transactions"] >= 1000]
    split_active_10_days = run_time_split("active_10_days_60_40", active_days, train_n=6)

    # Also measure how many cycles in data/processed/cycles.parquet changed between buggy start_ts and fixed end_ts PIT
    pit_diff = con.execute("""
        WITH base AS (SELECT * FROM cycles WHERE max_gap_h <= 24),
        c24_start AS (SELECT cycle_key, start_ts, unnest(path) AS acc FROM base),
        all_start AS (SELECT cycle_key, start_ts, unnest(path) AS acc FROM cycles),
        buggy_counts AS (
            SELECT a.cycle_key, a.acc, count(DISTINCT b.cycle_key) AS n_buggy
            FROM all_start a
            LEFT JOIN c24_start b
              ON b.acc = a.acc
             AND b.start_ts <= a.start_ts
             AND b.start_ts >= a.start_ts - INTERVAL 7 DAYS
            GROUP BY a.cycle_key, a.acc
        ),
        buggy AS (
            SELECT c.cycle_key,
                   coalesce(max(b.n_buggy), 0) AS buggy_acc_pit,
                   (CASE WHEN coalesce(max(b.n_buggy), 0) >= 4 THEN 45 ELSE 0 END)
                   + c.pts_ach + c.pts_three_hops + c.pts_fast AS buggy_score_pit
            FROM cycles c LEFT JOIN buggy_counts b USING (cycle_key)
            GROUP BY c.cycle_key, c.pts_ach, c.pts_three_hops, c.pts_fast
        )
        SELECT
            count(*) AS total_cycles_72h,
            sum(CASE WHEN c.account_cycles_pit <> b.buggy_acc_pit THEN 1 ELSE 0 END) AS diff_count_72h,
            sum(CASE WHEN c.risk_score_pit <> b.buggy_score_pit THEN 1 ELSE 0 END) AS diff_score_72h,
            sum(CASE WHEN c.max_gap_h <= 24 AND c.account_cycles_pit <> b.buggy_acc_pit THEN 1 ELSE 0 END) AS diff_count_24h,
            sum(CASE WHEN c.max_gap_h <= 24 AND c.risk_score_pit <> b.buggy_score_pit THEN 1 ELSE 0 END) AS diff_score_24h,
            sum(CASE WHEN c.max_gap_h <= 24 AND b.buggy_acc_pit > c.account_cycles_pit THEN 1 ELSE 0 END) AS leaked_higher_24h,
            sum(CASE WHEN c.max_gap_h <= 24 AND b.buggy_acc_pit < c.account_cycles_pit THEN 1 ELSE 0 END) AS missed_closed_24h
        FROM cycles c JOIN buggy b USING (cycle_key)
    """).fetchone()

    con.close()

    return {
        "matching_rules": {
            "exact_cycle_attempt_match": (
                "A detected cycle c matches a HI-Small_Patterns.txt attempt p iff the exact set of "
                "transaction IDs is identical: set(c.tx_ids) == set(p.tx_ids) (equivalent to cycle_key equality)."
            ),
            "overlap_attempt_match": (
                "A pattern attempt p is overlap-matched iff at least one transaction in p belongs to any "
                "detected cycle in scope: |set(p.tx_ids) & union(c.tx_ids)| >= 1."
            ),
            "transaction_level_match": (
                "A transaction tx_id is flagged iff it appears in at least one detected cycle in scope. "
                "Evaluated against Is Laundering = 1 (clean denominator 4,533; raw denominator 5,177) and "
                "against each pattern typology's clean transaction set."
            ),
            "cycle_level_laundering": (
                "Strict: all steps in the cycle have Is Laundering = 1 (laundering_steps == hops). "
                "Any-step: at least one step has Is Laundering = 1 (laundering_steps >= 1)."
            ),
            "time_split_attribution": (
                "Cycles and pattern attempts are assigned to train or test strictly by their closing day "
                "(end_day = YYYY-MM-DD of max transaction timestamp), preventing future-closure leakage."
            ),
        },
        "pit_bug_impact_on_hi_small": {
            "total_cycles_72h": int(pit_diff[0]),
            "cycles_with_changed_pit_count_72h": int(pit_diff[1]),
            "cycles_with_changed_pit_score_72h": int(pit_diff[2]),
            "cycles_with_changed_pit_count_24h": int(pit_diff[3]),
            "cycles_with_changed_pit_score_24h": int(pit_diff[4]),
            "cycles_24h_where_start_ts_leaked_unclosed_future_cycles": int(pit_diff[5]),
            "cycles_24h_where_start_ts_missed_already_closed_cycles": int(pit_diff[6]),
        },
        "full_dataset": {
            "window_24h": full_24h,
            "window_72h": full_72h,
        },
        "time_splits": {
            "primary_all_18_calendar_days_60_40": split_all_18_days,
            "sensitivity_active_10_days_60_40": split_active_10_days,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", default=None, help=f"Raw HI-Small dir (default: ${RAW_DATA_DIR_ENV} or data/raw)")
    parser.add_argument("--processed-dir", default=os.environ.get("DATA_DIR", "data/processed"))
    parser.add_argument("--out", default="data/processed/evaluation.json")
    args = parser.parse_args()

    res = evaluate(Path(args.processed_dir), args.raw_dir)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(f"Wrote {out} ({out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
