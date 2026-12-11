"""Unit tests for pure-NumPy LightGBM parity and Saabas reason codes."""
from __future__ import annotations

import json
from pathlib import Path

import lightgbm as lgb
import numpy as np

from pipeline.tx_features import CATEGORICAL_FEATURES, FEATURE_NAMES
from pipeline.tx_scoring import LightGBMNumpyModel, export_lgbm_model


def test_numpy_lgbm_exact_parity_and_saabas_additivity(tmp_path: Path):
    """Exported JSON model evaluated in pure NumPy must match LightGBM Booster.predict()."""
    rng = np.random.default_rng(123)
    n = 600
    n_feat = len(FEATURE_NAMES)
    X = rng.normal(0.0, 1.0, size=(n, n_feat)).astype(np.float32)

    cat_indices = [FEATURE_NAMES.index(c) for c in CATEGORICAL_FEATURES]
    for ci in cat_indices:
        X[:, ci] = rng.integers(0, 7, size=n).astype(np.float32)

    # Inject a few NaNs into numerical columns
    X[5, 0] = np.nan
    X[17, 12] = np.nan

    # Synthetic binary target driven by both categorical and numerical features
    logits = (
        1.2 * (X[:, FEATURE_NAMES.index("is_ach")] > 0.0)
        + 0.8 * (X[:, cat_indices[0]] == 0)
        + 0.9 * X[:, 0]
        - 0.7 * X[:, 12]
        + rng.normal(0, 0.3, size=n)
    )
    y = (logits > np.median(logits)).astype(np.int32)

    dtrain = lgb.Dataset(
        X,
        label=y,
        feature_name=list(FEATURE_NAMES),
        categorical_feature=list(CATEGORICAL_FEATURES),
    )
    booster = lgb.train(
        {
            "objective": "binary",
            "learning_rate": 0.1,
            "num_leaves": 15,
            "min_data_in_leaf": 10,
            "verbose": -1,
            "seed": 42,
        },
        dtrain,
        num_boost_round=25,
    )

    payload = export_lgbm_model(booster, FEATURE_NAMES, threshold=0.5, metadata={"test": True})
    model_path = tmp_path / "model.json"
    model_path.write_text(json.dumps(payload), encoding="utf-8")

    np_model = LightGBMNumpyModel.load(model_path)
    lgb_probs = booster.predict(X)
    np_probs = np_model.predict_proba(X)
    np_probs2, contrib = np_model.predict_with_contributions(X)

    np.testing.assert_allclose(np_probs, lgb_probs, rtol=1e-5, atol=1e-5)
    np.testing.assert_allclose(np_probs2, np_probs, rtol=1e-12, atol=1e-12)

    # Check Saabas additivity: sigmoid(base_margin + sum(contrib)) == np_probs
    recon_margin = np_model.base_margin + contrib.sum(axis=1)
    recon_probs = 1.0 / (1.0 + np.exp(-np.clip(recon_margin, -50.0, 50.0)))
    np.testing.assert_allclose(recon_probs, np_probs, rtol=1e-6, atol=1e-6)

    # Check plain-language reasons
    reasons = np_model.explain_row(X[0], contrib[0], top_k=3)
    assert 1 <= len(reasons) <= 3
    for r in reasons:
        assert set(r.keys()) == {"code", "label", "detail", "impact"}
        assert isinstance(r["detail"], str) and len(r["detail"]) > 3


def test_numpy_lgbm_exact_boundary_thresholds_zero_and_integers():
    """Regression test: when a feature has {-1.0, 0.0, >0} (like sec_since_last_tx), LightGBM emits
    threshold = -1e-35 (or sub-1e-7 floats). Rounding thresholds to 7 decimals collapses -1e-35 to 0.0
    and flips x == 0.0 to the wrong branch."""
    rng = np.random.default_rng(99)
    n = 1000
    X = np.zeros((n, len(FEATURE_NAMES)), dtype=np.float32)
    X[:, 0] = rng.choice([-1.0, 0.0, 60.0, 3600.0], size=n)
    y = (X[:, 0] >= 0.0).astype(np.int32)
    dtrain = lgb.Dataset(X, label=y, feature_name=list(FEATURE_NAMES))
    booster = lgb.train(
        {"objective": "binary", "num_leaves": 7, "min_data_in_leaf": 5, "verbose": -1, "seed": 99},
        dtrain,
        num_boost_round=10,
    )
    payload = export_lgbm_model(booster, FEATURE_NAMES, threshold=0.5, metadata={})
    np_model = LightGBMNumpyModel(payload)
    diff = float(np.max(np.abs(booster.predict(X) - np_model.predict_proba(X))))
    assert diff < 1e-7, f"Boundary threshold rounding caused parity drift: {diff}"


def test_nan_categorical_emits_no_runtime_warning_and_bit_identical_eval_sample():
    """Bug 6: NaN in categorical features must not emit RuntimeWarning, and predictions must be bit-identical."""
    from datetime import datetime
    import warnings
    import duckdb
    from pipeline.tx_features import compute_features_from_rows

    repo_root = Path(__file__).resolve().parent.parent
    model = LightGBMNumpyModel.load(repo_root / "data" / "processed" / "aml_lgbm_model.json")

    con = duckdb.connect(":memory:")
    rows_raw = con.execute(
        """
        SELECT tx_id, ts, src, dst, amount_received, currency_received,
               amount_paid, currency_paid, payment_format
        FROM read_parquet(?)
        ORDER BY tx_id
        LIMIT 200
        """,
        [str(repo_root / "data" / "processed" / "account_transactions.parquet")],
    ).fetchall()
    con.close()

    tuples = []
    for rid, (_tx_id, ts, src, dst, ar, cr, ap, cp, fmt) in enumerate(rows_raw, start=1):
        fb, fa = src.split("_", 1)
        tb, ta = dst.split("_", 1)
        dt = datetime.strptime(str(ts)[:16], "%Y-%m-%d %H:%M")
        tuples.append((rid, dt, fb, fa, tb, ta, float(ar), cr, float(ap), cp, fmt))

    _, X = compute_features_from_rows(tuples)
    X_nan = X.copy()
    for ci_name in CATEGORICAL_FEATURES:
        X_nan[:10, FEATURE_NAMES.index(ci_name)] = np.nan

    # Must emit zero RuntimeWarnings even when categorical features contain NaN
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        probs = model.predict_proba(X)
        probs2, contrib = model.predict_with_contributions(X)
        probs_nan = model.predict_proba(X_nan)
        probs_nan2, contrib_nan = model.predict_with_contributions(X_nan)

    # Bit-identical between predict_proba and predict_with_contributions
    np.testing.assert_array_equal(probs, probs2)
    np.testing.assert_array_equal(probs_nan, probs_nan2)

    # Exact scalar reference traversal (no vectorized NaN cast) must be bit-identical on both clean & NaN samples
    def _scalar_predict_proba(X_in: np.ndarray) -> np.ndarray:
        X64 = np.asarray(X_in, dtype=np.float64)
        out = np.zeros(X64.shape[0], dtype=np.float64)
        for i in range(X64.shape[0]):
            margin = 0.0
            for tree in model.trees:
                node = 0
                while tree.left[node] >= 0:
                    val = X64[i, tree.feat[node]]
                    cmask = int(tree.cat_mask[node])
                    if np.isnan(val):
                        go_left = tree.default_left[node] == 1
                    elif cmask != 0:
                        ci = int(np.rint(val))
                        go_left = (0 <= ci < 62) and (((1 << ci) & cmask) != 0)
                    else:
                        go_left = val <= tree.thresh[node]
                    node = int(tree.left[node] if go_left else tree.right[node])
                margin += float(tree.value[node])
            clipped = min(max(margin, -50.0), 50.0)
            out[i] = 1.0 / (1.0 + np.exp(-clipped))
        return out

    np.testing.assert_array_equal(probs, _scalar_predict_proba(X))
    np.testing.assert_array_equal(probs_nan, _scalar_predict_proba(X_nan))
    assert contrib.shape == X.shape and contrib_nan.shape == X_nan.shape
