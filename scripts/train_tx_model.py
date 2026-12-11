"""Train, evaluate, and export the leak-free transaction-level AML LightGBM model.

Usage:
    python scripts/train_tx_model.py \
        --hi-small C:/Users/AD/Downloads/BFF4030_DoAn_K234141669/HI-Small_Trans.csv \
        --li-small C:/Users/AD/Downloads/aml-data/LI-Small_Trans.csv

Outputs:
    data/processed/aml_lgbm_model.json   (< 5 MB pure-NumPy serving artifact)
    data/processed/model_eval.json       (all measured splits, baselines, LI-Small OOS, feature importance)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

import duckdb
import lightgbm as lgb
import numpy as np
from sklearn.metrics import average_precision_score, precision_recall_curve, roc_auc_score

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pipeline.tx_features import (  # noqa: E402
    CATEGORICAL_FEATURES,
    FEATURE_NAMES,
    materialize_features_table,
)
from pipeline.tx_scoring import LightGBMNumpyModel, export_lgbm_model  # noqa: E402

RAW_CSV_COLUMNS = {
    "Timestamp": "VARCHAR",
    "From Bank": "VARCHAR",
    "From Account": "VARCHAR",
    "To Bank": "VARCHAR",
    "To Account": "VARCHAR",
    "Amount Received": "DOUBLE",
    "Receiving Currency": "VARCHAR",
    "Amount Paid": "DOUBLE",
    "Payment Currency": "VARCHAR",
    "Payment Format": "VARCHAR",
    "Is Laundering": "INTEGER",
}

TRAIN_DAYS = ("2022-09-01", "2022-09-02", "2022-09-03", "2022-09-04", "2022-09-05", "2022-09-06")
VAL_DAYS = ("2022-09-07", "2022-09-08")
TEST_DAYS = ("2022-09-09", "2022-09-10")
ACTIVE_DAYS = TRAIN_DAYS + VAL_DAYS + TEST_DAYS

DEGREE_ONLY_FEATURES = [
    "src_out_cnt_1h",
    "src_out_cnt_24h",
    "src_out_cnt_7d",
    "dst_in_cnt_1h",
    "dst_in_cnt_24h",
    "dst_in_cnt_7d",
    "src_in_cnt_1h",
    "src_in_cnt_24h",
    "src_in_cnt_7d",
    "dst_out_cnt_1h",
    "dst_out_cnt_24h",
    "dst_out_cnt_7d",
    "src_unique_dst_1h",
    "src_unique_dst_24h",
    "src_unique_dst_7d",
    "dst_unique_src_1h",
    "dst_unique_src_24h",
    "dst_unique_src_7d",
]

PRECISION_KS = (100, 500, 1000)
DAILY_BUDGETS = (100, 250, 500)


def _setup_duckdb(temp_dir: str) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(":memory:")
    con.execute("PRAGMA threads=6")
    con.execute("PRAGMA memory_limit='8GB'")
    con.execute("SET preserve_insertion_order=false")
    td = temp_dir.replace("\\", "/").replace("'", "''")
    con.execute(f"PRAGMA temp_directory='{td}'")
    return con


def _load_csv_temp_table(con: duckdb.DuckDBPyConnection, csv_path: Path, table_name: str = "raw_tx") -> None:
    p = csv_path.as_posix().replace("'", "''")
    cols_sql = ", ".join(f"'{k}': '{v}'" for k, v in RAW_CSV_COLUMNS.items())
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE {table_name} AS
        SELECT
            (row_number() OVER ())::BIGINT AS row_id,
            strptime(Timestamp, '%Y/%m/%d %H:%M') AS ts,
            replace(substr(Timestamp, 1, 10), '/', '-') AS day,
            "From Bank" AS from_bank,
            "From Account" AS from_account,
            "To Bank" AS to_bank,
            "To Account" AS to_account,
            "Amount Received" AS amount_received,
            "Receiving Currency" AS receiving_currency,
            "Amount Paid" AS amount_paid,
            "Payment Currency" AS payment_currency,
            "Payment Format" AS payment_format,
            "Is Laundering"::TINYINT AS label
        FROM read_csv('{p}', header=true, columns={{{cols_sql}}})
    """)


def extract_dataset_arrays(
    csv_path: Path, temp_dir: str
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute leak-free features for HI-Small into memory (X: float32[N, F], y: int8[N], days: str[N])."""
    t0 = time.perf_counter()
    con = _setup_duckdb(temp_dir)
    try:
        _load_csv_temp_table(con, csv_path, "raw_tx")
        print(f"Loaded {csv_path.name} into DuckDB in {time.perf_counter() - t0:.1f}s", flush=True)
        materialize_features_table(con, "raw_tx", "tx_features")
        print(f"Computed features in {time.perf_counter() - t0:.1f}s", flush=True)

        n = int(con.sql("SELECT count(*) FROM raw_tx").fetchall()[0][0])
        X = np.empty((n, len(FEATURE_NAMES)), dtype=np.float32)
        y = np.empty(n, dtype=np.int8)
        days = np.empty(n, dtype="<U10")
        reader = con.sql("""
            SELECT r.day, r.label, f.* EXCLUDE (row_id)
            FROM tx_features f
            JOIN raw_tx r USING (row_id)
        """).to_arrow_reader(batch_size=250_000)
        pos = 0
        for batch in reader:
            k = batch.num_rows
            days[pos : pos + k] = np.asarray(batch.column("day").to_pylist(), dtype="<U10")
            y[pos : pos + k] = batch.column("label").to_numpy(zero_copy_only=False).astype(np.int8)
            for j, name in enumerate(FEATURE_NAMES):
                X[pos : pos + k, j] = batch.column(name).to_numpy(zero_copy_only=False).astype(np.float32)
            pos += k
        con.execute("DROP TABLE raw_tx")
        con.execute("DROP TABLE tx_features")
        assert pos == n, f"Row count mismatch: read {pos} vs expected {n}"
        print(
            f"Extracted {n:,} rows x {len(FEATURE_NAMES)} features from {csv_path.name} "
            f"in {time.perf_counter() - t0:.1f}s (laundering={int(y.sum()):,})",
            flush=True,
        )
        return X, y, days
    finally:
        con.close()


def choose_val_threshold(y_val: np.ndarray, p_val: np.ndarray) -> tuple[float, dict[str, float]]:
    """Choose classification threshold strictly on validation set maximizing F1."""
    prec, rec, thr = precision_recall_curve(y_val, p_val)
    # precision_recall_curve returns len(thr) == len(prec) - 1
    p_cut = prec[:-1]
    r_cut = rec[:-1]
    denom = p_cut + r_cut
    f1s = np.divide(2.0 * p_cut * r_cut, denom, out=np.zeros_like(denom, dtype=np.float64), where=denom > 0)
    best_i = int(np.argmax(f1s))
    best_thr = float(thr[best_i])
    return best_thr, {
        "val_f1_at_threshold": round(float(f1s[best_i]), 6),
        "val_precision_at_threshold": round(float(p_cut[best_i]), 6),
        "val_recall_at_threshold": round(float(r_cut[best_i]), 6),
    }


def evaluate_predictions(
    y: np.ndarray,
    scores: np.ndarray,
    days: np.ndarray,
    threshold: float,
    ks: tuple[int, ...] = PRECISION_KS,
    daily_budgets: tuple[int, ...] = DAILY_BUDGETS,
) -> dict[str, Any]:
    """Compute PR-AUC, ROC-AUC, F1/P/R at threshold, Precision@k, and Recall@daily alert budget."""
    n = int(len(y))
    pos = int(y.sum())
    base_rate = pos / n if n > 0 else 0.0
    pr_auc = float(average_precision_score(y, scores)) if 0 < pos < n else 0.0
    roc_auc = float(roc_auc_score(y, scores)) if 0 < pos < n else 0.0

    preds = scores >= threshold
    tp = int(np.sum(preds & (y == 1)))
    predicted = int(np.sum(preds))
    prec = tp / predicted if predicted > 0 else 0.0
    rec = tp / pos if pos > 0 else 0.0
    f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0

    # Precision@k (overall ranking)
    order = np.argsort(-scores, kind="mergesort")
    y_sorted = y[order]
    p_at_k: dict[str, dict[str, Any]] = {}
    for k in ks:
        k_eff = min(k, n)
        tp_k = int(y_sorted[:k_eff].sum())
        pk = tp_k / k_eff if k_eff > 0 else 0.0
        rk = tp_k / pos if pos > 0 else 0.0
        p_at_k[str(k)] = {
            "k": k,
            "k_effective": k_eff,
            "tp": tp_k,
            "precision": round(pk, 6),
            "recall": round(rk, 6),
            "lift": round(pk / base_rate, 2) if base_rate > 0 else 0.0,
        }

    # Recall & Precision at fixed daily alert budgets (top B highest-scoring tx per day)
    unique_days = sorted(set(days.tolist()))
    daily_budget_metrics: dict[str, dict[str, Any]] = {}
    for budget in daily_budgets:
        tot_flagged = 0
        tot_tp = 0
        for d in unique_days:
            mask = days == d
            d_scores = scores[mask]
            d_y = y[mask]
            k_day = min(budget, len(d_y))
            if k_day <= 0:
                continue
            if k_day == len(d_y):
                top_idx = np.arange(len(d_y))
            else:
                top_idx = np.argpartition(-d_scores, k_day - 1)[:k_day]
            tot_flagged += k_day
            tot_tp += int(d_y[top_idx].sum())
        d_prec = tot_tp / tot_flagged if tot_flagged > 0 else 0.0
        d_rec = tot_tp / pos if pos > 0 else 0.0
        daily_budget_metrics[str(budget)] = {
            "alerts_per_day": budget,
            "days": len(unique_days),
            "total_alerts": tot_flagged,
            "tp": tot_tp,
            "precision": round(d_prec, 6),
            "recall": round(d_rec, 6),
            "lift": round(d_prec / base_rate, 2) if base_rate > 0 else 0.0,
        }

    return {
        "rows": n,
        "positives": pos,
        "base_rate": round(base_rate, 6),
        "days": unique_days,
        "pr_auc": round(pr_auc, 6),
        "roc_auc": round(roc_auc, 6),
        "threshold": round(float(threshold), 6),
        "at_threshold": {
            "tp": tp,
            "predicted": predicted,
            "actual": pos,
            "precision": round(prec, 6),
            "recall": round(rec, 6),
            "f1": round(f1, 6),
            "lift": round(prec / base_rate, 2) if base_rate > 0 else 0.0,
        },
        "precision_at_k": p_at_k,
        "daily_alert_budget": daily_budget_metrics,
    }


def evaluate_cycle_rule_baseline(
    processed_dir: Path,
    test_days: tuple[str, ...],
    raw_test_rows: int,
    raw_test_pos: int,
) -> dict[str, Any]:
    """Evaluate the existing 2-3 hop cycle rule (<=24h, tau=0 and PIT>=60) on the exact Test days."""
    con = duckdb.connect(":memory:")
    d = processed_dir.as_posix().replace("'", "''")
    con.execute(f"CREATE TABLE cycles AS SELECT * FROM read_parquet('{d}/cycles.parquet')")
    con.execute(f"CREATE TABLE cycle_edges AS SELECT * FROM read_parquet('{d}/cycle_edges.parquet')")
    day_list = ", ".join(f"'{x}'" for x in test_days)

    out: dict[str, Any] = {}
    for name, min_pit in [("cycle_rule_24h", 0), ("cycle_rule_24h_pit60", 60)]:
        row = con.execute(f"""
            WITH c AS (
                SELECT cycle_key FROM cycles
                WHERE max_gap_h <= 24 AND risk_score_pit >= {min_pit}
            ),
            tx AS (
                SELECT DISTINCT e.tx_id, e.label
                FROM cycle_edges e
                JOIN c USING (cycle_key)
                WHERE substr(e.ts, 1, 10) IN ({day_list})
            )
            SELECT count(*) AS predicted, coalesce(sum(label), 0) AS tp FROM tx
        """).fetchone()
        pred, tp = int(row[0]), int(row[1])
        prec = tp / pred if pred > 0 else 0.0
        rec = tp / raw_test_pos if raw_test_pos > 0 else 0.0
        f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        base_rate = raw_test_pos / raw_test_rows if raw_test_rows > 0 else 0.0
        out[name] = {
            "tp": tp,
            "predicted": pred,
            "actual": raw_test_pos,
            "precision": round(prec, 6),
            "recall": round(rec, 6),
            "f1": round(f1, 6),
            "lift": round(prec / base_rate, 2) if base_rate > 0 else 0.0,
        }
    con.close()
    return out


def score_li_small_streaming(
    li_csv: Path,
    model: LightGBMNumpyModel,
    temp_dir: str,
) -> dict[str, Any]:
    """Stream LI-Small through DuckDB features and score with the FROZEN pure-NumPy model."""
    t0 = time.perf_counter()
    con = _setup_duckdb(temp_dir)
    try:
        _load_csv_temp_table(con, li_csv, "raw_tx")
        print(f"Loaded {li_csv.name} into DuckDB in {time.perf_counter() - t0:.1f}s", flush=True)
        materialize_features_table(con, "raw_tx", "tx_features")
        print(f"Computed LI-Small features in {time.perf_counter() - t0:.1f}s", flush=True)

        n = int(con.sql("SELECT count(*) FROM raw_tx").fetchall()[0][0])
        days = np.empty(n, dtype="<U10")
        y = np.empty(n, dtype=np.int8)
        probs = np.empty(n, dtype=np.float64)
        reader = con.sql("""
            SELECT r.day, r.label, f.* EXCLUDE (row_id)
            FROM tx_features f
            JOIN raw_tx r USING (row_id)
        """).to_arrow_reader(batch_size=250_000)
        pos = 0
        for batch in reader:
            n_c = batch.num_rows
            days[pos : pos + n_c] = np.asarray(batch.column("day").to_pylist(), dtype="<U10")
            y[pos : pos + n_c] = batch.column("label").to_numpy(zero_copy_only=False).astype(np.int8)
            X_c = np.empty((n_c, len(FEATURE_NAMES)), dtype=np.float32)
            for j, name in enumerate(FEATURE_NAMES):
                X_c[:, j] = batch.column(name).to_numpy(zero_copy_only=False).astype(np.float32)
            probs[pos : pos + n_c] = model.predict_proba(X_c)
            pos += n_c
            if pos % 1_000_000 < n_c:
                print(f"  LI-Small scored {pos:,} / {n:,} rows ({time.perf_counter() - t0:.1f}s)", flush=True)
        con.execute("DROP TABLE raw_tx")
        con.execute("DROP TABLE tx_features")
        assert pos == n, f"LI-Small row count mismatch: read {pos} vs expected {n}"
        print(
            f"Finished scoring LI-Small ({len(y):,} rows, laundering={int(y.sum()):,}) "
            f"in {time.perf_counter() - t0:.1f}s",
            flush=True,
        )

        active_mask = np.isin(days, ACTIVE_DAYS)
        days910_mask = np.isin(days, TEST_DAYS)
        tail_mask = ~active_mask

        return {
            "dataset": "IBM AML LI-Small (out-of-sample, frozen HI-Small model, no retraining)",
            "active_days_1_10": evaluate_predictions(
                y[active_mask], probs[active_mask], days[active_mask], model.threshold
            ),
            "days_9_10_window": evaluate_predictions(
                y[days910_mask], probs[days910_mask], days[days910_mask], model.threshold
            ),
            "drain_out_tail_days_11_17": evaluate_predictions(
                y[tail_mask], probs[tail_mask], days[tail_mask], model.threshold
            ),
            "all_days": evaluate_predictions(y, probs, days, model.threshold),
        }
    finally:
        con.close()


def train_and_evaluate(hi_csv: Path, li_csv: Path | None, processed_dir: Path) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="aml_duck_") as tmp_dir:
        X, y, days = extract_dataset_arrays(hi_csv, tmp_dir)

        m_train = np.isin(days, TRAIN_DAYS)
        m_val = np.isin(days, VAL_DAYS)
        m_test = np.isin(days, TEST_DAYS)
        m_tail_11_18 = ~np.isin(days, ACTIVE_DAYS)
        m_tail_12_18 = m_tail_11_18 & (days != "2022-09-11")

        X_tr, y_tr = X[m_train], y[m_train]
        X_va, y_va, d_va = X[m_val], y[m_val], days[m_val]
        X_te, y_te, d_te = X[m_test], y[m_test], days[m_test]
        X_tail, y_tail, d_tail = X[m_tail_11_18], y[m_tail_11_18], days[m_tail_11_18]
        X_tail12, y_tail12, d_tail12 = X[m_tail_12_18], y[m_tail_12_18], days[m_tail_12_18]

        print(
            f"Split sizes: train={len(y_tr):,} ({int(y_tr.sum()):+} pos), "
            f"val={len(y_va):,} ({int(y_va.sum()):,} pos), "
            f"test={len(y_te):,} ({int(y_te.sum()):,} pos), "
            f"tail_11_18={len(y_tail):,} ({int(y_tail.sum()):,} pos)",
            flush=True,
        )

        # Train LightGBM (select scale_pos_weight strictly on validation PR-AUC)
        dtrain = lgb.Dataset(
            X_tr,
            label=y_tr,
            feature_name=list(FEATURE_NAMES),
            categorical_feature=list(CATEGORICAL_FEATURES),
            free_raw_data=False,
        )
        dval = lgb.Dataset(
            X_va,
            label=y_va,
            reference=dtrain,
            feature_name=list(FEATURE_NAMES),
            categorical_feature=list(CATEGORICAL_FEATURES),
            free_raw_data=False,
        )

        best_booster = None
        best_val_ap = -1.0
        best_spw = 1.0
        for spw in (1.0, 5.0):
            params = {
                "objective": "binary",
                "metric": ["average_precision", "binary_logloss"],
                "boosting_type": "gbdt",
                "learning_rate": 0.05,
                "num_leaves": 31,
                "max_depth": 7,
                "min_data_in_leaf": 100,
                "feature_fraction": 0.8,
                "bagging_fraction": 0.8,
                "bagging_freq": 1,
                "lambda_l1": 1.0,
                "lambda_l2": 5.0,
                "scale_pos_weight": spw,
                "num_threads": 12,
                "seed": 42,
                "verbose": -1,
            }
            t_fit = time.perf_counter()
            booster = lgb.train(
                params,
                dtrain,
                num_boost_round=350,
                valid_sets=[dval],
                callbacks=[lgb.early_stopping(stopping_rounds=40, first_metric_only=True, verbose=False)],
            )
            p_va_cand = booster.predict(X_va)
            ap_va = float(average_precision_score(y_va, p_va_cand))
            print(
                f"  LightGBM (scale_pos_weight={spw}): best_iter={booster.best_iteration}, "
                f"val PR-AUC={ap_va:.4f} ({time.perf_counter() - t_fit:.1f}s)",
                flush=True,
            )
            if ap_va > best_val_ap:
                best_val_ap = ap_va
                best_booster = booster
                best_spw = spw

        assert best_booster is not None
        p_val = best_booster.predict(X_va)
        val_threshold, val_thr_info = choose_val_threshold(y_va, p_val)
        print(f"Selected validation threshold={val_threshold:.5f} -> {val_thr_info}", flush=True)

        # Export compact pure-NumPy model artifact (< 5 MB) and verify exact parity
        model_path = processed_dir / "aml_lgbm_model.json"
        model_payload = export_lgbm_model(
            best_booster,
            FEATURE_NAMES,
            threshold=val_threshold,
            metadata={
                "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "trained_on": "HI-Small active days 1-6 (2022-09-01..2022-09-06)",
                "validated_on": "HI-Small active days 7-8 (2022-09-07..2022-09-08)",
                "num_trees": int(best_booster.num_trees()),
                "scale_pos_weight": best_spw,
                "val_pr_auc": round(best_val_ap, 6),
                "val_f1_at_threshold": val_thr_info["val_f1_at_threshold"],
            },
        )
        model_path.write_text(json.dumps(model_payload, separators=(",", ":")), encoding="utf-8")
        model_bytes = model_path.stat().st_size
        print(f"Saved {model_path} ({model_bytes / 1e6:.3f} MB, {best_booster.num_trees()} trees)", flush=True)
        assert model_bytes < 5_000_000, f"Model file exceeds 5 MB: {model_bytes}"

        # Load frozen NumPy model and verify parity on 5,000 test rows
        np_model = LightGBMNumpyModel.load(model_path)
        sample_lgb = best_booster.predict(X_te[:5000])
        sample_np = np_model.predict_proba(X_te[:5000])
        max_parity_diff = float(np.max(np.abs(sample_lgb - sample_np)))
        print(f"Serving parity check (5,000 test rows): max |lgb - numpy| = {max_parity_diff:.2e}", flush=True)
        assert max_parity_diff < 1e-4, f"Parity diff too large: {max_parity_diff}"

        # Score HI-Small splits using the exact frozen NumPy model
        p_val_np = np_model.predict_proba(X_va)
        p_test_np = np_model.predict_proba(X_te)
        p_tail_np = np_model.predict_proba(X_tail)
        p_tail12_np = np_model.predict_proba(X_tail12)

        val_metrics = evaluate_predictions(y_va, p_val_np, d_va, val_threshold)
        test_metrics = evaluate_predictions(y_te, p_test_np, d_te, val_threshold)
        tail_11_18_metrics = evaluate_predictions(y_tail, p_tail_np, d_tail, val_threshold)
        tail_12_18_metrics = evaluate_predictions(y_tail12, p_tail12_np, d_tail12, val_threshold)

        # Feature importance (gain & split)
        gains = best_booster.feature_importance(importance_type="gain")
        splits = best_booster.feature_importance(importance_type="split")
        total_gain = float(np.sum(gains)) or 1.0
        feat_imp = sorted(
            [
                {
                    "feature": fname,
                    "gain": round(float(g), 2),
                    "gain_pct": round(100.0 * float(g) / total_gain, 3),
                    "splits": int(s),
                }
                for fname, g, s in zip(FEATURE_NAMES, gains, splits)
            ],
            key=lambda r: r["gain"],
            reverse=True,
        )

        # Sample reason codes on top 10 test alerts
        top10_idx = np.argsort(-p_test_np)[:10]
        top10_probs, top10_contrib = np_model.predict_with_contributions(X_te[top10_idx])
        sample_alert_reasons = [
            {
                "rank": rank + 1,
                "score_pct": round(float(top10_probs[rank]) * 100.0, 2),
                "is_laundering": int(y_te[top10_idx[rank]]),
                "day": str(d_te[top10_idx[rank]]),
                "reasons": np_model.explain_row(X_te[top10_idx[rank]], top10_contrib[rank], top_k=3),
            }
            for rank in range(len(top10_idx))
        ]

        # Baselines on the EXACT same Test split (2022-09-09..10)
        # 1. Existing rule-based 2-3 hop cycle detector (tau=0 and PIT>=60)
        rule_baselines = evaluate_cycle_rule_baseline(
            processed_dir, TEST_DAYS, len(y_te), int(y_te.sum())
        )

        # 2. Degree-only baseline: (a) LightGBM on past-only degree features, (b) simple 24h degree rank
        deg_idx = [FEATURE_NAMES.index(f) for f in DEGREE_ONLY_FEATURES]
        d_deg_tr = lgb.Dataset(X_tr[:, deg_idx], label=y_tr, feature_name=DEGREE_ONLY_FEATURES)
        d_deg_va = lgb.Dataset(X_va[:, deg_idx], label=y_va, reference=d_deg_tr, feature_name=DEGREE_ONLY_FEATURES)
        deg_booster = lgb.train(
            {
                "objective": "binary",
                "metric": "average_precision",
                "learning_rate": 0.05,
                "num_leaves": 31,
                "min_data_in_leaf": 100,
                "num_threads": 12,
                "seed": 42,
                "verbose": -1,
            },
            d_deg_tr,
            num_boost_round=200,
            valid_sets=[d_deg_va],
            callbacks=[lgb.early_stopping(stopping_rounds=25, verbose=False)],
        )
        deg_val_p = deg_booster.predict(X_va[:, deg_idx])
        deg_thr, _ = choose_val_threshold(y_va, deg_val_p)
        deg_lgbm_test = evaluate_predictions(y_te, deg_booster.predict(X_te[:, deg_idx]), d_te, deg_thr)

        # Simple degree-only heuristic: src_out_cnt_24h + dst_in_cnt_24h
        i_so24 = FEATURE_NAMES.index("src_out_cnt_24h")
        i_di24 = FEATURE_NAMES.index("dst_in_cnt_24h")
        deg_raw_va = X_va[:, i_so24] + X_va[:, i_di24]
        deg_raw_te = X_te[:, i_so24] + X_te[:, i_di24]
        deg_raw_thr, _ = choose_val_threshold(y_va, deg_raw_va)
        deg_raw_test = evaluate_predictions(y_te, deg_raw_te, d_te, deg_raw_thr)

        # 3. Amount-only baseline: log_amount_usd
        i_amt = FEATURE_NAMES.index("log_amount_usd")
        amt_thr, _ = choose_val_threshold(y_va, X_va[:, i_amt])
        amt_test = evaluate_predictions(y_te, X_te[:, i_amt], d_te, amt_thr)

        # Free HI-Small matrices before scoring LI-Small
        del X, X_tr, X_va, X_te, X_tail, X_tail12, dtrain, dval

        # Out-of-sample LI-Small evaluation (frozen model, zero retraining)
        li_eval = None
        if li_csv is not None and li_csv.exists():
            li_eval = score_li_small_streaming(li_csv, np_model, tmp_dir)

        result = {
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "model": {
                "path": "data/processed/aml_lgbm_model.json",
                "size_bytes": model_bytes,
                "size_mb": round(model_bytes / 1e6, 3),
                "num_features": len(FEATURE_NAMES),
                "feature_names": list(FEATURE_NAMES),
                "num_trees": int(best_booster.num_trees()),
                "scale_pos_weight": best_spw,
                "threshold_selected_on_validation": round(val_threshold, 6),
                "serving_parity_max_abs_diff": float(f"{max_parity_diff:.2e}"),
            },
            "split_design": {
                "description": "Strict chronological split of the 10 active HI-Small simulation days (60% train / 20% validation / 20% test). Threshold selected on validation only. Drain-out tail (days 11-18) excluded from headline and reported separately.",
                "train_days": list(TRAIN_DAYS),
                "val_days": list(VAL_DAYS),
                "test_days": list(TEST_DAYS),
                "train_rows": int(len(y_tr)),
                "train_positives": int(y_tr.sum()),
            },
            "hi_small": {
                "validation": val_metrics,
                "test_headline": test_metrics,
                "drain_out_tail_days_11_18": tail_11_18_metrics,
                "drain_out_tail_days_12_18": tail_12_18_metrics,
            },
            "baselines_on_hi_small_test": {
                "cycle_rule_24h": rule_baselines["cycle_rule_24h"],
                "cycle_rule_24h_pit60": rule_baselines["cycle_rule_24h_pit60"],
                "degree_only_lgbm": deg_lgbm_test,
                "degree_only_heuristic_24h": deg_raw_test,
                "amount_only_usd": amt_test,
            },
            "feature_importance_top25": feat_imp[:25],
            "sample_test_alert_reasons": sample_alert_reasons,
            "li_small_out_of_sample": li_eval,
        }

        eval_path = processed_dir / "model_eval.json"
        eval_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"\nSaved evaluation report to {eval_path}", flush=True)
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Train and evaluate transaction-level AML LightGBM model")
    parser.add_argument(
        "--hi-small",
        default="C:/Users/AD/Downloads/BFF4030_DoAn_K234141669/HI-Small_Trans.csv",
        help="Path to read-only HI-Small_Trans.csv",
    )
    parser.add_argument(
        "--li-small",
        default="C:/Users/AD/Downloads/aml-data/LI-Small_Trans.csv",
        help="Path to read-only LI-Small_Trans.csv (out-of-sample)",
    )
    parser.add_argument(
        "--out-dir",
        default=str(REPO_ROOT / "data" / "processed"),
        help="Output directory for model artifact and model_eval.json",
    )
    args = parser.parse_args()

    res = train_and_evaluate(
        Path(args.hi_small),
        Path(args.li_small) if args.li_small else None,
        Path(args.out_dir),
    )

    te = res["hi_small"]["test_headline"]
    print("\n=== HEADLINE: HI-Small Test (Days 9-10) ===")
    print(f"PR-AUC: {te['pr_auc']:.4f} | ROC-AUC: {te['roc_auc']:.4f}")
    print(f"At val threshold ({te['threshold']:.4f}): P={te['at_threshold']['precision']:.4f}, R={te['at_threshold']['recall']:.4f}, F1={te['at_threshold']['f1']:.4f}")
    print(f"Precision@100={te['precision_at_k']['100']['precision']:.4f}, @500={te['precision_at_k']['500']['precision']:.4f}, @1000={te['precision_at_k']['1000']['precision']:.4f}")
    print(f"Daily budget recall: @100/d={te['daily_alert_budget']['100']['recall']:.4f}, @250/d={te['daily_alert_budget']['250']['recall']:.4f}, @500/d={te['daily_alert_budget']['500']['recall']:.4f}")

    if res["li_small_out_of_sample"]:
        li = res["li_small_out_of_sample"]["active_days_1_10"]
        print("\n=== OUT-OF-SAMPLE: LI-Small Active Days 1-10 (Frozen Model) ===")
        print(f"PR-AUC: {li['pr_auc']:.4f} | ROC-AUC: {li['roc_auc']:.4f}")
        print(f"At frozen HI threshold: P={li['at_threshold']['precision']:.4f}, R={li['at_threshold']['recall']:.4f}, F1={li['at_threshold']['f1']:.4f}")
        print(f"Precision@100={li['precision_at_k']['100']['precision']:.4f}, @500={li['precision_at_k']['500']['precision']:.4f}, @1000={li['precision_at_k']['1000']['precision']:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
