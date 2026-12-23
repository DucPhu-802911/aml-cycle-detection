"""Lightweight pure-NumPy LightGBM binary classifier evaluator and Saabas reason-code engine.

Serves exact LightGBM predictions and per-transaction plain-language reason codes using
ONLY NumPy + Python stdlib (no lightgbm / scipy / shap required at serve time).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from pipeline.tx_features import CURRENCIES, FEATURE_NAMES, PAYMENT_FORMATS

# Group raw features into concise compliance reason codes
FEATURE_TO_REASON_GROUP: dict[str, tuple[str, str]] = {
    "payment_format_id": ("PAYMENT_RAIL", "Payment rail risk"),
    "is_ach": ("PAYMENT_RAIL", "Payment rail risk"),
    "payment_currency_id": ("CURRENCY_CORRIDOR", "Currency / FX corridor"),
    "receiving_currency_id": ("CURRENCY_CORRIDOR", "Currency / FX corridor"),
    "is_cross_currency": ("CURRENCY_CORRIDOR", "Currency / FX corridor"),
    "fx_implied_ratio": ("CURRENCY_CORRIDOR", "Currency / FX corridor"),
    "is_same_bank": ("BANK_CORRIDOR", "Bank-pair structure"),
    "is_self_transfer": ("SELF_TRANSFER", "Self-transfer pattern"),
    "bank_pair_cnt_24h": ("BANK_CORRIDOR", "Bank-pair structure"),
    "log_amount_usd": ("AMOUNT_ANOMALY", "Transaction amount profile"),
    "amount_is_round": ("AMOUNT_ANOMALY", "Transaction amount profile"),
    "src_amt_vs_mean_7d": ("AMOUNT_NOVELTY", "Unusual amount vs history"),
    "dst_amt_vs_mean_7d": ("AMOUNT_NOVELTY", "Unusual amount vs history"),
    "src_amt_z_7d": ("AMOUNT_NOVELTY", "Unusual amount vs history"),
    "hour_of_day": ("TIMING_CADENCE", "Timing & cadence"),
    "src_sec_since_last_out": ("TIMING_CADENCE", "Timing & cadence"),
    "dst_sec_since_last_in": ("TIMING_CADENCE", "Timing & cadence"),
    "src_sec_since_last_in": ("RAPID_RELAY", "Rapid pass-through relay"),
    "src_out_cnt_1h": ("SENDER_VELOCITY", "Sender velocity & volume"),
    "src_out_cnt_24h": ("SENDER_VELOCITY", "Sender velocity & volume"),
    "src_out_cnt_7d": ("SENDER_VELOCITY", "Sender velocity & volume"),
    "src_out_amt_1h": ("SENDER_VELOCITY", "Sender velocity & volume"),
    "src_out_amt_24h": ("SENDER_VELOCITY", "Sender velocity & volume"),
    "src_out_amt_7d": ("SENDER_VELOCITY", "Sender velocity & volume"),
    "dst_in_cnt_1h": ("RECEIVER_VELOCITY", "Receiver velocity & volume"),
    "dst_in_cnt_24h": ("RECEIVER_VELOCITY", "Receiver velocity & volume"),
    "dst_in_cnt_7d": ("RECEIVER_VELOCITY", "Receiver velocity & volume"),
    "dst_in_amt_1h": ("RECEIVER_VELOCITY", "Receiver velocity & volume"),
    "dst_in_amt_24h": ("RECEIVER_VELOCITY", "Receiver velocity & volume"),
    "dst_in_amt_7d": ("RECEIVER_VELOCITY", "Receiver velocity & volume"),
    "src_in_cnt_1h": ("PASS_THROUGH", "Pass-through / layering flow"),
    "src_in_cnt_24h": ("PASS_THROUGH", "Pass-through / layering flow"),
    "src_in_cnt_7d": ("PASS_THROUGH", "Pass-through / layering flow"),
    "src_in_amt_1h": ("PASS_THROUGH", "Pass-through / layering flow"),
    "src_in_amt_24h": ("PASS_THROUGH", "Pass-through / layering flow"),
    "src_in_amt_7d": ("PASS_THROUGH", "Pass-through / layering flow"),
    "dst_out_cnt_1h": ("PASS_THROUGH", "Pass-through / layering flow"),
    "dst_out_cnt_24h": ("PASS_THROUGH", "Pass-through / layering flow"),
    "dst_out_cnt_7d": ("PASS_THROUGH", "Pass-through / layering flow"),
    "dst_out_amt_24h": ("PASS_THROUGH", "Pass-through / layering flow"),
    "dst_out_amt_7d": ("PASS_THROUGH", "Pass-through / layering flow"),
    "src_pass_through_cnt_24h": ("PASS_THROUGH", "Pass-through / layering flow"),
    "src_in_to_out_amt_match_24h": ("PASS_THROUGH", "Pass-through / layering flow"),
    "src_gather_scatter_24h": ("GATHER_SCATTER", "Gather-scatter hub behavior"),
    "dst_gather_scatter_24h": ("GATHER_SCATTER", "Gather-scatter hub behavior"),
    "src_unique_src_24h": ("GATHER_SCATTER", "Gather-scatter hub behavior"),
    "dst_unique_dst_24h": ("GATHER_SCATTER", "Gather-scatter hub behavior"),
    "pair_cnt_24h": ("COUNTERPARTY_NOVELTY", "Counterparty familiarity"),
    "pair_cnt_7d": ("COUNTERPARTY_NOVELTY", "Counterparty familiarity"),
    "pair_is_new_7d": ("COUNTERPARTY_NOVELTY", "Counterparty familiarity"),
    "src_unique_dst_1h": ("FAN_OUT_BURST", "Fan-out dispersion burst"),
    "src_unique_dst_24h": ("FAN_OUT_BURST", "Fan-out dispersion burst"),
    "src_unique_dst_7d": ("FAN_OUT_BURST", "Fan-out dispersion burst"),
    "src_fanout_burst_1h_24h": ("FAN_OUT_BURST", "Fan-out dispersion burst"),
    "src_out_unique_ratio_24h": ("FAN_OUT_BURST", "Fan-out dispersion burst"),
    "dst_unique_src_1h": ("FAN_IN_BURST", "Fan-in collection burst"),
    "dst_unique_src_24h": ("FAN_IN_BURST", "Fan-in collection burst"),
    "dst_unique_src_7d": ("FAN_IN_BURST", "Fan-in collection burst"),
    "dst_fanin_burst_1h_24h": ("FAN_IN_BURST", "Fan-in collection burst"),
    "dst_in_unique_ratio_24h": ("FAN_IN_BURST", "Fan-in collection burst"),
    "rev_pair_cnt_24h": ("ROUND_TRIP", "Round-trip return transfer"),
    "rev_pair_cnt_7d": ("ROUND_TRIP", "Round-trip return transfer"),
    "rev_pair_amt_24h": ("ROUND_TRIP", "Round-trip return transfer"),
    "rev_pair_min_gap_h": ("ROUND_TRIP", "Round-trip return transfer"),
    "rev_pair_amt_ratio": ("ROUND_TRIP", "Round-trip return transfer"),
    "src_inout_cnt_ratio_24h": ("IN_OUT_IMBALANCE", "Rolling in/out flow ratio"),
    "src_inout_amt_ratio_24h": ("IN_OUT_IMBALANCE", "Rolling in/out flow ratio"),
    "src_inout_amt_ratio_7d": ("IN_OUT_IMBALANCE", "Rolling in/out flow ratio"),
    "dst_inout_cnt_ratio_24h": ("IN_OUT_IMBALANCE", "Rolling in/out flow ratio"),
    "dst_inout_amt_ratio_24h": ("IN_OUT_IMBALANCE", "Rolling in/out flow ratio"),
}


@dataclass
class CompiledTree:
    left: np.ndarray          # int32[M], -1 for leaf
    right: np.ndarray         # int32[M], -1 for leaf
    feat: np.ndarray          # int16[M], -1 for leaf
    thresh: np.ndarray        # float64[M]
    cat_mask: np.ndarray      # int64[M], non-zero for categorical split
    default_left: np.ndarray  # uint8[M]
    value: np.ndarray         # float64[M], internal_value or leaf_value


def _flatten_lgbm_tree(tree_structure: dict[str, Any]) -> dict[str, list]:
    """Flatten a LightGBM tree_structure dict into compact parallel arrays."""
    left: list[int] = []
    right: list[int] = []
    feat: list[int] = []
    thresh: list[float] = []
    cat_mask: list[int] = []
    default_left: list[int] = []
    value: list[float] = []

    def visit(node: dict[str, Any]) -> int:
        idx = len(left)
        left.append(-1)
        right.append(-1)
        feat.append(-1)
        thresh.append(0.0)
        cat_mask.append(0)
        default_left.append(1)
        value.append(0.0)

        if "leaf_value" in node:
            value[idx] = float(node["leaf_value"])
            return idx

        feat[idx] = int(node["split_feature"])
        value[idx] = float(node.get("internal_value", 0.0))
        default_left[idx] = 1 if node.get("default_left", True) else 0
        dtype = node.get("decision_type", "<=")
        if dtype == "==":
            # Pipe-separated categorical indices that go LEFT
            mask = 0
            raw = str(node["threshold"])
            for tok in raw.split("||"):
                if tok:
                    mask |= 1 << int(tok)
            cat_mask[idx] = mask
            thresh[idx] = 0.0
        else:
            thresh[idx] = float(node["threshold"])
            cat_mask[idx] = 0

        l_idx = visit(node["left_child"])
        r_idx = visit(node["right_child"])
        left[idx] = l_idx
        right[idx] = r_idx
        return idx

    visit(tree_structure)
    return {
        "l": left,
        "r": right,
        "f": feat,
        "t": thresh,
        "c": cat_mask,
        "d": default_left,
        "v": value,
    }


def export_lgbm_model(
    booster: Any,
    feature_names: list[str] | tuple[str, ...],
    threshold: float,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Export a trained LightGBM binary booster to a compact, safe JSON dict."""
    dump = booster.dump_model()
    trees = [_flatten_lgbm_tree(t["tree_structure"]) for t in dump["tree_info"]]
    return {
        "format_version": 1,
        "model_type": "lightgbm_binary",
        "feature_names": list(feature_names),
        "threshold": float(threshold),
        "metadata": metadata,
        "trees": trees,
    }


class LightGBMNumpyModel:
    """Exact pure-NumPy LightGBM binary scorer with Saabas per-row reason codes."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.feature_names: tuple[str, ...] = tuple(payload["feature_names"])
        self.feature_idx: dict[str, int] = {n: i for i, n in enumerate(self.feature_names)}
        self.threshold: float = float(payload["threshold"])
        self.metadata: dict[str, Any] = dict(payload.get("metadata", {}))
        self.trees: list[CompiledTree] = [
            CompiledTree(
                left=np.asarray(t["l"], dtype=np.int32),
                right=np.asarray(t["r"], dtype=np.int32),
                feat=np.asarray(t["f"], dtype=np.int16),
                thresh=np.asarray(t["t"], dtype=np.float64),
                cat_mask=np.asarray(t["c"], dtype=np.int64),
                default_left=np.asarray(t["d"], dtype=np.uint8),
                value=np.asarray(t["v"], dtype=np.float64),
            )
            for t in payload["trees"]
        ]
        self.base_margin: float = float(sum(t.value[0] for t in self.trees))

    @classmethod
    def load(cls, path: str | Path) -> "LightGBMNumpyModel":
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f))

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Exact binary probabilities matching lightgbm.Booster.predict(X)."""
        n = X.shape[0]
        if n == 0:
            return np.empty(0, dtype=np.float64)
        X64 = np.asarray(X, dtype=np.float64)
        margin = np.zeros(n, dtype=np.float64)
        row_arange = np.arange(n, dtype=np.int32)

        for tree in self.trees:
            node = np.zeros(n, dtype=np.int32)
            active = tree.left[node] >= 0
            while np.any(active):
                idx = row_arange[active]
                cur = node[idx]
                fidx = tree.feat[cur]
                vals = X64[idx, fidx]
                cmask = tree.cat_mask[cur]
                is_cat = cmask != 0
                is_nan = np.isnan(vals)

                go_left = np.empty(len(idx), dtype=bool)
                if np.any(is_cat):
                    c_vals = vals[is_cat]
                    c_nan = is_nan[is_cat]
                    c_int = np.rint(np.where(c_nan, -1.0, c_vals)).astype(np.int64)
                    in_range = (c_int >= 0) & (c_int < 62)
                    bit = np.where(in_range, np.left_shift(1, np.clip(c_int, 0, 61)), 0)
                    c_left = (bit & cmask[is_cat]) != 0
                    go_left[is_cat] = np.where(c_nan, tree.default_left[cur[is_cat]] == 1, c_left)
                num = ~is_cat
                if np.any(num):
                    n_left = vals[num] <= tree.thresh[cur[num]]
                    go_left[num] = np.where(is_nan[num], tree.default_left[cur[num]] == 1, n_left)

                node[idx] = np.where(go_left, tree.left[cur], tree.right[cur])
                active = tree.left[node] >= 0
            margin += tree.value[node]

        # Numerically stable sigmoid
        clipped = np.clip(margin, -50.0, 50.0)
        return 1.0 / (1.0 + np.exp(-clipped))

    def predict_with_contributions(
        self, X: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return (probabilities[N], feature_contributions[N, F]) using exact Saabas paths.

        Invariant: `base_margin + contributions.sum(axis=1) == raw_margin`.
        """
        n, n_feat = X.shape
        if n == 0:
            return np.empty(0, dtype=np.float64), np.empty((0, n_feat), dtype=np.float64)
        X64 = np.asarray(X, dtype=np.float64)
        margin = np.zeros(n, dtype=np.float64)
        contrib = np.zeros((n, n_feat), dtype=np.float64)
        row_arange = np.arange(n, dtype=np.int32)

        for tree in self.trees:
            node = np.zeros(n, dtype=np.int32)
            active = tree.left[node] >= 0
            while np.any(active):
                idx = row_arange[active]
                cur = node[idx]
                fidx = tree.feat[cur]
                vals = X64[idx, fidx]
                cmask = tree.cat_mask[cur]
                is_cat = cmask != 0
                is_nan = np.isnan(vals)

                go_left = np.empty(len(idx), dtype=bool)
                if np.any(is_cat):
                    c_vals = vals[is_cat]
                    c_nan = is_nan[is_cat]
                    c_int = np.rint(np.where(c_nan, -1.0, c_vals)).astype(np.int64)
                    in_range = (c_int >= 0) & (c_int < 62)
                    bit = np.where(in_range, np.left_shift(1, np.clip(c_int, 0, 61)), 0)
                    c_left = (bit & cmask[is_cat]) != 0
                    go_left[is_cat] = np.where(c_nan, tree.default_left[cur[is_cat]] == 1, c_left)
                num = ~is_cat
                if np.any(num):
                    n_left = vals[num] <= tree.thresh[cur[num]]
                    go_left[num] = np.where(is_nan[num], tree.default_left[cur[num]] == 1, n_left)

                nxt = np.where(go_left, tree.left[cur], tree.right[cur])
                delta = tree.value[nxt] - tree.value[cur]
                np.add.at(contrib, (idx, fidx), delta)
                node[idx] = nxt
                active = tree.left[node] >= 0
            margin += tree.value[node]

        clipped = np.clip(margin, -50.0, 50.0)
        probs = 1.0 / (1.0 + np.exp(-clipped))
        return probs, contrib

    def explain_row(
        self,
        x_row: np.ndarray,
        contrib_row: np.ndarray,
        top_k: int = 3,
        exclude: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        """Convert per-feature Saabas contributions into plain-language compliance reasons.

        `exclude`: reason codes whose inputs the caller does not have, so stating them would be untrue.
        """
        fmap = {name: float(x_row[i]) for i, name in enumerate(self.feature_names)}
        group_scores: dict[str, float] = {}
        group_labels: dict[str, str] = {}

        for i, fname in enumerate(self.feature_names):
            code, label = FEATURE_TO_REASON_GROUP.get(fname, (fname.upper(), fname))
            if code in exclude:
                continue
            group_scores[code] = group_scores.get(code, 0.0) + float(contrib_row[i])
            group_labels[code] = label

        # Prefer positive risk drivers; if none are positive, show the top contributors closest to 0
        positive = [(c, s) for c, s in group_scores.items() if s > 0.05]
        if positive:
            ranked = sorted(positive, key=lambda kv: kv[1], reverse=True)[:top_k]
        else:
            ranked = sorted(group_scores.items(), key=lambda kv: kv[1], reverse=True)[:1]

        reasons: list[dict[str, Any]] = []
        for code, score in ranked:
            reasons.append({
                "code": code,
                "label": group_labels[code],
                "detail": _format_reason_detail(code, fmap),
                "impact": round(score, 3),
            })
        return reasons


def _format_reason_detail(code: str, f: dict[str, float]) -> str:
    fmt_i = int(round(f.get("payment_format_id", -1)))
    fmt_name = PAYMENT_FORMATS[fmt_i] if 0 <= fmt_i < len(PAYMENT_FORMATS) else "Other"
    pcur_i = int(round(f.get("payment_currency_id", -1)))
    rcur_i = int(round(f.get("receiving_currency_id", -1)))
    pcur = CURRENCIES[pcur_i] if 0 <= pcur_i < len(CURRENCIES) else "Other"
    rcur = CURRENCIES[rcur_i] if 0 <= rcur_i < len(CURRENCIES) else "Other"
    amt_usd = max(math.expm1(f.get("log_amount_usd", 0.0)), 0.0)

    if code == "PAYMENT_RAIL":
        return f"Uses {fmt_name} payment rail"
    if code == "CURRENCY_CORRIDOR":
        if f.get("is_cross_currency", 0.0) > 0.5:
            return f"Cross-currency transfer ({pcur} -> {rcur}, FX ratio {f.get('fx_implied_ratio', 1.0):.2f})"
        return f"Currency corridor {pcur}"
    if code == "BANK_CORRIDOR":
        same = "same-bank" if f.get("is_same_bank", 0.0) > 0.5 else "cross-bank"
        return f"{same.capitalize()} transfer ({int(f.get('bank_pair_cnt_24h', 0))} bank-pair tx in 24h)"
    if code == "SELF_TRANSFER":
        return "Sender and receiver are the same account" if f.get("is_self_transfer", 0.0) > 0.5 else "Third-party transfer"
    if code == "AMOUNT_ANOMALY":
        rnd = " (round amount)" if f.get("amount_is_round", 0.0) > 0.5 else ""
        return f"Transfer amount ~${amt_usd:,.0f} USD{rnd}"
    if code == "AMOUNT_NOVELTY":
        ratio = f.get("src_amt_vs_mean_7d", 1.0)
        return f"Amount ~${amt_usd:,.0f} USD ({ratio:.1f}x sender 7d average)"
    if code == "ROUND_TRIP":
        cnt = int(f.get("rev_pair_cnt_24h", 0))
        gap = f.get("rev_pair_min_gap_h", 169.0)
        if cnt > 0:
            return f"Reverse transfer from recipient in last 24h ({cnt} tx, {gap:.1f}h gap)"
        return f"Reverse-pair activity in trailing 7d ({int(f.get('rev_pair_cnt_7d', 0))} tx)"
    if code == "FAN_OUT_BURST":
        return (
            f"Sender reached {int(f.get('src_unique_dst_24h', 0))} distinct recipients in 24h "
            f"({int(f.get('src_unique_dst_1h', 0))} in 1h)"
        )
    if code == "FAN_IN_BURST":
        return (
            f"Recipient collected from {int(f.get('dst_unique_src_24h', 0))} distinct senders in 24h "
            f"({int(f.get('dst_unique_src_1h', 0))} in 1h)"
        )
    if code == "GATHER_SCATTER":
        return (
            f"Hub flow: sender saw {int(f.get('src_unique_src_24h', 0))} senders & "
            f"{int(f.get('src_unique_dst_24h', 0))} recipients in 24h"
        )
    if code == "PASS_THROUGH":
        return (
            f"Pass-through activity: sender received {int(f.get('src_in_cnt_24h', 0))} & "
            f"sent {int(f.get('src_out_cnt_24h', 0))} tx in 24h"
        )
    if code == "RAPID_RELAY":
        sec = f.get("src_sec_since_last_in", -1.0)
        if sec >= 0:
            return f"Forwarded funds {sec / 60.0:.0f} min after last incoming transfer"
        return "No recent incoming relay before transfer"
    if code == "COUNTERPARTY_NOVELTY":
        if f.get("pair_is_new_7d", 0.0) > 0.5:
            return "First transfer between this sender and receiver in 7d"
        return f"Repeated pair ({int(f.get('pair_cnt_7d', 0))} tx in 7d)"
    if code == "SENDER_VELOCITY":
        return f"Sender activity: {int(f.get('src_out_cnt_1h', 0))} tx in 1h, {int(f.get('src_out_cnt_24h', 0))} in 24h"
    if code == "RECEIVER_VELOCITY":
        return f"Receiver activity: {int(f.get('dst_in_cnt_1h', 0))} tx in 1h, {int(f.get('dst_in_cnt_24h', 0))} in 24h"
    if code == "IN_OUT_IMBALANCE":
        return f"Sender 24h in/out count ratio {f.get('src_inout_cnt_ratio_24h', 1.0):.2f}"
    if code == "TIMING_CADENCE":
        sec = f.get("src_sec_since_last_out", -1.0)
        if sec >= 0:
            return f"Hour {int(f.get('hour_of_day', 0)):02d}:00; {sec / 60.0:.0f} min since sender's prior tx"
        return f"Hour {int(f.get('hour_of_day', 0)):02d}:00; first outgoing tx in 7d"
    return code.replace("_", " ").capitalize()


def risk_band_from_score(score_0_100: float, threshold: float) -> str:
    """Map probability score [0, 100] to High / Medium / Low band relative to validation threshold."""
    t_pct = threshold * 100.0
    if score_0_100 >= max(t_pct, 50.0):
        return "High"
    if score_0_100 >= t_pct * 0.5:
        return "Medium"
    return "Low"
