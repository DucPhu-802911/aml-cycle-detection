"""Evaluate the aml_sanctions screener on the labelled dev/test query set.

Produces ``data/sanctions/eval_report.json`` with:
- Immutable provenance SHA-256 hashes for the snapshot Parquet (and manifest /
  content hash), evaluation pairs JSONL, and ``config/sanctions.yml``.
- Automated dev/test leakage verification across both positive targets and
  hard-negative source entities.
- Full-precision score comparison (matching ``SanctionsScreener.screen``).
- Both **query-level** metrics (``query_precision`` / ``precision``, ``recall``,
  ``f1``, ``fpr``, ``top1_target_recall``) and **hit-level** metrics
  (``hit_precision_strict``, ``hit_precision_acceptable``, ``total_hits_returned``,
  ``extra_alerts_for_review``, ``ambiguous_queries``).
- Threshold sweep across ``[0.70, 0.98]`` for both ``dev`` and ``test`` splits.
- Warm single-call latency distribution (p50, p95, p99, mean, max in ms) and
  cold index load time.

Discipline: thresholds are chosen strictly on ``dev`` (using ``--dev-only``)
and frozen in ``config/sanctions.yml`` before measuring on ``test``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from aml_sanctions.config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_MANIFEST_PATH,
    DEFAULT_PARQUET_PATH,
    load_config,
)
from aml_sanctions.match import Hit, SanctionsScreener

DEFAULT_PAIRS_PATH = REPO_ROOT / "data" / "sanctions" / "eval_pairs.jsonl"
DEFAULT_REPORT_PATH = REPO_ROOT / "data" / "sanctions" / "eval_report.json"

SWEEP_THRESHOLDS: tuple[float, ...] = (
    0.70,
    0.74,
    0.78,
    0.80,
    0.82,
    0.84,
    0.86,
    0.88,
    0.90,
    0.92,
    0.94,
    0.96,
    0.98,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def load_eval_pairs(path: Path) -> list[dict[str, Any]]:
    pairs: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            pairs.append(json.loads(line))
    return pairs


def validate_eval_pairs_no_leakage(pairs: list[dict[str, Any]]) -> dict[str, int]:
    """Verify zero source-entity or query leakage between dev and test splits.

    Checks all positive ``(expected_list, expected_entry_id)`` targets,
    ``acceptable_matches``, and hard-negative ``(source_list, source_entry_id)``
    source entities. Raises ``ValueError`` if any entity or query overlaps.
    """
    split_entities: dict[str, set[tuple[str, str]]] = {"dev": set(), "test": set()}
    split_queries: dict[str, set[str]] = {"dev": set(), "test": set()}

    for pair in pairs:
        split = pair.get("split")
        if split not in ("dev", "test"):
            raise ValueError(f"Unsupported split {split!r} on pair {pair.get('id')}")

        q_key = " ".join(str(pair["query"]).lower().split())
        split_queries[split].add(q_key)

        if pair["is_match"]:
            exp_list = pair.get("expected_list")
            exp_id = pair.get("expected_entry_id")
            if not exp_list or not exp_id:
                raise ValueError(f"Positive pair {pair.get('id')} missing expected target")
            split_entities[split].add((str(exp_list), str(exp_id)))
            for acc in pair.get("acceptable_matches") or ():
                split_entities[split].add((str(acc["list"]), str(acc["entry_id"])))
        else:
            cat = str(pair.get("category", ""))
            if cat.startswith("hard_negative") or cat == "dob_mismatch_negative":
                src_list = pair.get("source_list")
                src_id = pair.get("source_entry_id")
                if not src_list or not src_id:
                    raise ValueError(
                        f"Hard negative {pair.get('id')} ({cat}) missing source_list/source_entry_id"
                    )
                split_entities[split].add((str(src_list), str(src_id)))

    entity_overlap = split_entities["dev"] & split_entities["test"]
    if entity_overlap:
        raise ValueError(
            f"Dev/test source-entity leakage detected ({len(entity_overlap)} entities): "
            f"{sorted(entity_overlap)[:5]}"
        )
    query_overlap = split_queries["dev"] & split_queries["test"]
    if query_overlap:
        raise ValueError(
            f"Dev/test query overlap detected ({len(query_overlap)} queries): "
            f"{sorted(query_overlap)[:5]}"
        )

    return {
        "dev_unique_entities": len(split_entities["dev"]),
        "test_unique_entities": len(split_entities["test"]),
    }


def evaluate_at_threshold(
    cached_hits: list[tuple[dict[str, Any], list[Hit]]],
    threshold: float,
    *,
    include_errors: bool = False,
) -> dict[str, Any]:
    """Compute query-level and hit-level metrics at ``threshold`` using full-precision scores."""
    tp = 0
    fp = 0
    fn = 0
    tn = 0
    top1_exact = 0
    positives_total = 0
    negatives_total = 0
    ambiguous_queries = 0

    total_hits_returned = 0
    relevant_hits_strict = 0
    relevant_hits_acceptable = 0
    extra_hits_on_positives_strict = 0
    extra_hits_on_positives_unexplained = 0
    false_positive_hits = 0

    by_category: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "tp": 0, "fp": 0, "fn": 0, "tn": 0}
    )
    false_positives: list[dict[str, Any]] = []
    false_negatives: list[dict[str, Any]] = []
    extra_hits_detail: list[dict[str, Any]] = []

    for pair, raw_hits in cached_hits:
        # Full-precision threshold comparison (identical to SanctionsScreener.screen)
        hits = [h for h in raw_hits if h.score >= threshold]
        cat = pair["category"]
        by_category[cat]["total"] += 1
        total_hits_returned += len(hits)

        if pair.get("ambiguous"):
            ambiguous_queries += 1

        if pair["is_match"]:
            positives_total += 1
            exp_list = str(pair["expected_list"])
            exp_id = str(pair["expected_entry_id"])
            acceptable_keys: set[tuple[str, str]] = {(exp_list, exp_id)}
            for acc in pair.get("acceptable_matches") or ():
                acceptable_keys.add((str(acc["list"]), str(acc["entry_id"])))

            matched_target = any(
                h.list == exp_list and h.entry_id == exp_id for h in hits
            )

            q_rel_strict = 0
            q_rel_acc = 0
            q_unexplained: list[dict[str, Any]] = []
            for h in hits:
                hkey = (h.list, h.entry_id)
                if hkey == (exp_list, exp_id):
                    q_rel_strict += 1
                    q_rel_acc += 1
                elif hkey in acceptable_keys:
                    q_rel_acc += 1
                else:
                    q_unexplained.append(
                        {
                            "list": h.list,
                            "entry_id": h.entry_id,
                            "primary_name": h.primary_name,
                            "matched_name": h.matched_name,
                            "score": h.score,
                        }
                    )

            relevant_hits_strict += q_rel_strict
            relevant_hits_acceptable += q_rel_acc
            extra_hits_on_positives_strict += len(hits) - q_rel_strict
            extra_hits_on_positives_unexplained += len(hits) - q_rel_acc

            if include_errors and q_unexplained:
                extra_hits_detail.append(
                    {
                        "id": pair["id"],
                        "query": pair["query"],
                        "category": cat,
                        "ambiguous": bool(pair.get("ambiguous", False)),
                        "expected": f"{exp_list}:{exp_id}",
                        "extra_hits": q_unexplained,
                    }
                )

            if matched_target:
                tp += 1
                by_category[cat]["tp"] += 1
                if hits and hits[0].list == exp_list and hits[0].entry_id == exp_id:
                    top1_exact += 1
            else:
                fn += 1
                by_category[cat]["fn"] += 1
                if include_errors:
                    best_target = next(
                        (
                            h
                            for h in raw_hits
                            if h.list == exp_list and h.entry_id == exp_id
                        ),
                        None,
                    )
                    false_negatives.append(
                        {
                            "id": pair["id"],
                            "query": pair["query"],
                            "category": cat,
                            "expected": f"{exp_list}:{exp_id}",
                            "target_score_below_cutoff": best_target.score if best_target else None,
                            "top_hit": hits[0].to_dict() if hits else None,
                        }
                    )
        else:
            negatives_total += 1
            false_positive_hits += len(hits)
            if hits:
                fp += 1
                by_category[cat]["fp"] += 1
                if include_errors:
                    false_positives.append(
                        {
                            "id": pair["id"],
                            "query": pair["query"],
                            "category": cat,
                            "hits_count": len(hits),
                            "top_hit": hits[0].to_dict(),
                        }
                    )
            else:
                tn += 1
                by_category[cat]["tn"] += 1

    query_precision = tp / (tp + fp) if (tp + fp) > 0 else 1.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (
        (2 * query_precision * recall / (query_precision + recall))
        if (query_precision + recall) > 0
        else 0.0
    )
    fpr = fp / (fp + tn) if (fp + tn) > 0 else 0.0
    top1_acc = top1_exact / positives_total if positives_total > 0 else 0.0

    hit_precision_strict = (
        relevant_hits_strict / total_hits_returned if total_hits_returned > 0 else 1.0
    )
    hit_precision_acceptable = (
        relevant_hits_acceptable / total_hits_returned if total_hits_returned > 0 else 1.0
    )
    extra_alerts_for_review = extra_hits_on_positives_strict + false_positive_hits
    unexplained_extra_alerts = extra_hits_on_positives_unexplained + false_positive_hits

    result: dict[str, Any] = {
        "threshold": threshold,
        "total": positives_total + negatives_total,
        "positives": positives_total,
        "negatives": negatives_total,
        "ambiguous_queries": ambiguous_queries,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(query_precision, 4),
        "query_precision": round(query_precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "fpr": round(fpr, 4),
        "top1_target_recall": round(top1_acc, 4),
        "total_hits_returned": total_hits_returned,
        "relevant_hits_strict": relevant_hits_strict,
        "relevant_hits_acceptable": relevant_hits_acceptable,
        "extra_hits_on_positives_strict": extra_hits_on_positives_strict,
        "extra_hits_on_positives_unexplained": extra_hits_on_positives_unexplained,
        "false_positive_hits": false_positive_hits,
        "extra_alerts_for_review": extra_alerts_for_review,
        "unexplained_extra_alerts": unexplained_extra_alerts,
        "hit_precision_strict": round(hit_precision_strict, 4),
        "hit_precision_acceptable": round(hit_precision_acceptable, 4),
    }
    if include_errors:
        result["by_category"] = dict(sorted(by_category.items()))
        result["false_positives"] = false_positives
        result["false_negatives"] = false_negatives
        result["extra_hits_on_positives_detail"] = extra_hits_detail
    return result


def run_evaluation(
    pairs_path: Path = DEFAULT_PAIRS_PATH,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    config_path: Path = DEFAULT_CONFIG_PATH,
    report_path: Path | None = DEFAULT_REPORT_PATH,
    latency_rounds: int = 3,
    dev_only: bool = False,
) -> dict[str, Any]:
    """Evaluate the pairs; ``dev_only`` checks leakage on all of them but never screens a test query."""
    manifest_path = parquet_path.parent / "manifest.json"
    if not manifest_path.exists() and parquet_path == DEFAULT_PARQUET_PATH:
        manifest_path = DEFAULT_MANIFEST_PATH
    # Digests are taken before measuring and checked again before reporting, so a refresh or an edit in
    # between can never bind the results to other inputs.
    inputs = [p for p in (parquet_path, manifest_path, pairs_path, config_path) if p.exists()]
    digests = {p: _sha256_file(p) for p in inputs}
    manifest_data: dict[str, Any] = {}
    if manifest_path.exists():
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest_data.get("parquet_sha256") != digests[parquet_path]:
            raise ValueError(f"{manifest_path} does not describe {parquet_path} (parquet_sha256 differs)")

    cfg = load_config(config_path)
    pairs = load_eval_pairs(pairs_path)
    leakage_stats = validate_eval_pairs_no_leakage(pairs)
    if dev_only:
        pairs = [p for p in pairs if p["split"] == "dev"]

    t_load0 = time.perf_counter()
    screener = SanctionsScreener.from_parquet(parquet_path, config=cfg)
    load_ms = (time.perf_counter() - t_load0) * 1000.0

    # Warm-up pass (not included in latency stats)
    for pair in pairs[:10]:
        screener.screen(
            pair["query"],
            entity_type=pair.get("entity_type"),
            dob=pair.get("dob"),
        )

    # Measure single-call latency at the configured threshold across all queries
    latencies_ms: list[float] = []
    for _ in range(max(1, latency_rounds)):
        for pair in pairs:
            t0 = time.perf_counter()
            screener.screen(
                pair["query"],
                entity_type=pair.get("entity_type"),
                dob=pair.get("dob"),
            )
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
    latencies_ms.sort()

    # Collect hits down to the lowest sweep threshold using full-precision scores
    min_sweep = min(min(SWEEP_THRESHOLDS), cfg.matching.threshold)
    cached_by_split: dict[str, list[tuple[dict[str, Any], list[Hit]]]] = defaultdict(list)
    all_cached: list[tuple[dict[str, Any], list[Hit]]] = []

    for pair in pairs:
        hits = screener.screen(
            pair["query"],
            entity_type=pair.get("entity_type"),
            dob=pair.get("dob"),
            threshold=min_sweep,
        )
        item = (pair, hits)
        cached_by_split[pair["split"]].append(item)
        all_cached.append(item)

    configured_threshold = cfg.matching.threshold
    splits_report: dict[str, Any] = {}
    for split_name in ("dev",) if dev_only else ("dev", "test"):
        split_items = cached_by_split.get(split_name, [])
        splits_report[split_name] = {
            "at_configured_threshold": evaluate_at_threshold(
                split_items, configured_threshold, include_errors=True
            ),
            "threshold_sweep": [
                evaluate_at_threshold(split_items, th, include_errors=False)
                for th in SWEEP_THRESHOLDS
            ],
        }

    overall_at_cfg = evaluate_at_threshold(
        all_cached, configured_threshold, include_errors=False
    )

    changed = [str(p) for p in inputs if _sha256_file(p) != digests[p]]
    if changed:
        raise RuntimeError(f"Inputs changed while measuring; nothing was reported: {', '.join(changed)}")

    snapshot_meta: dict[str, Any] = {
        "parquet_path": str(parquet_path.relative_to(REPO_ROOT)).replace("\\", "/")
        if parquet_path.is_relative_to(REPO_ROOT)
        else str(parquet_path),
        "parquet_sha256": digests[parquet_path],
        "entry_count": screener.entry_count,
        "indexed_name_count": screener.indexed_name_count,
    }
    if manifest_data:
        snapshot_meta["manifest_sha256"] = digests[manifest_path]
        snapshot_meta["snapshot_id"] = manifest_data.get("snapshot_id")
        snapshot_meta["entries_content_sha256"] = manifest_data.get("entries_content_sha256")
        snapshot_meta["versions"] = manifest_data.get("versions")

    report = {
        "generated_at": _utc_now_iso(),
        "snapshot": snapshot_meta,
        "config": {
            "config_path": str(config_path.relative_to(REPO_ROOT)).replace("\\", "/")
            if config_path.is_relative_to(REPO_ROOT)
            else str(config_path),
            "config_sha256": digests[config_path],
            "threshold": configured_threshold,
            "weights": {
                "token_sort": cfg.matching.weights.token_sort,
                "token_set": cfg.matching.weights.token_set,
                "jaro_winkler": cfg.matching.weights.jaro_winkler,
            },
            "blocking": {
                "max_candidates": cfg.matching.blocking.max_candidates,
                "max_token_df": cfg.matching.blocking.max_token_df,
                "max_trigram_df": cfg.matching.blocking.max_trigram_df,
            },
        },
        "eval_set": {
            "pairs_path": str(pairs_path.relative_to(REPO_ROOT)).replace("\\", "/")
            if pairs_path.is_relative_to(REPO_ROOT)
            else str(pairs_path),
            "pairs_sha256": digests[pairs_path],
            "total_queries": len(pairs),
            "dev_queries": len(cached_by_split.get("dev", [])),
            "test_queries": len(cached_by_split.get("test", [])),
            "leakage_check_passed": True,
            **leakage_stats,
            "split_policy": (
                "Source entities partitioned strictly between dev and test prior to generating "
                "both positives and hard negatives; zero source-entity or query overlap verified "
                "automatically; threshold tuned strictly on dev and frozen before reporting test."
            ),
        },
        "latency_ms": {
            "cold_index_load_ms": round(load_ms, 2),
            "measured_calls": len(latencies_ms),
            "mean_ms": round(statistics.mean(latencies_ms), 3),
            "p50_ms": round(_percentile(latencies_ms, 50), 3),
            "p95_ms": round(_percentile(latencies_ms, 95), 3),
            "p99_ms": round(_percentile(latencies_ms, 99), 3),
            "max_ms": round(latencies_ms[-1], 3) if latencies_ms else 0.0,
        },
        "splits": splits_report,
        "overall_at_configured_threshold": overall_at_cfg,
    }

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate sanctions screening on dev/test pairs.")
    parser.add_argument("--pairs", type=Path, default=DEFAULT_PAIRS_PATH)
    parser.add_argument("--parquet", type=Path, default=DEFAULT_PARQUET_PATH)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT_PATH)
    parser.add_argument("--latency-rounds", type=int, default=3)
    parser.add_argument(
        "--dev-only",
        action="store_true",
        help="Print dev split metrics and sweep only (for threshold selection without peeking at test).",
    )
    args = parser.parse_args(argv)

    report = run_evaluation(
        pairs_path=args.pairs,
        parquet_path=args.parquet,
        config_path=args.config,
        report_path=None if args.dev_only else args.report,
        latency_rounds=args.latency_rounds,
        dev_only=args.dev_only,
    )

    lat = report["latency_ms"]
    print(
        f"Snapshot: {report['snapshot']['entry_count']} entries "
        f"({report['snapshot']['indexed_name_count']} indexed names) | "
        f"parquet_sha256={report['snapshot']['parquet_sha256'][:12]} | "
        f"load={lat['cold_index_load_ms']:.1f}ms"
    )
    print(
        f"Latency ({lat['measured_calls']} calls): "
        f"p50={lat['p50_ms']:.2f}ms  p95={lat['p95_ms']:.2f}ms  "
        f"p99={lat['p99_ms']:.2f}ms  max={lat['max_ms']:.2f}ms"
    )

    splits_to_show = ("dev",) if args.dev_only else ("dev", "test")
    for split in splits_to_show:
        m = report["splits"][split]["at_configured_threshold"]
        print(
            f"\n[{split.upper()} @ threshold={m['threshold']:.2f}] "
            f"QueryP={m['query_precision']:.4f}  R={m['recall']:.4f}  F1={m['f1']:.4f}  "
            f"FPR={m['fpr']:.4f}  (TP={m['tp']} FP={m['fp']} FN={m['fn']} TN={m['tn']})"
        )
        print(
            f"  Hits: total={m['total_hits_returned']}  "
            f"HitP_strict={m['hit_precision_strict']:.4f}  "
            f"HitP_acceptable={m['hit_precision_acceptable']:.4f}  "
            f"extra_alerts={m['extra_alerts_for_review']} "
            f"(unexplained={m['unexplained_extra_alerts']}, ambiguous_queries={m['ambiguous_queries']})"
        )
        if m["false_positives"]:
            print("  False Positives:")
            for fp in m["false_positives"]:
                th = fp["top_hit"]
                print(
                    f"    - {fp['id']} {fp['query']!r} ({fp['category']}) -> "
                    f"{th['list']}:{th['entry_id']} {th['matched_name']!r} score={th['score']:.4f} {th['reasons']}"
                )
        if m["false_negatives"]:
            print("  False Negatives:")
            for fn in m["false_negatives"]:
                ts = fn["target_score_below_cutoff"]
                ts_s = f"{ts:.4f}" if isinstance(ts, float) else str(ts)
                print(
                    f"    - {fn['id']} {fn['query']!r} ({fn['category']}) expected={fn['expected']} "
                    f"target_score={ts_s}"
                )
        print(f"  Sweep ({split}):")
        for row in report["splits"][split]["threshold_sweep"]:
            print(
                f"    th={row['threshold']:.2f}  QueryP={row['query_precision']:.4f}  "
                f"HitP_acc={row['hit_precision_acceptable']:.4f}  "
                f"R={row['recall']:.4f}  F1={row['f1']:.4f}  FPR={row['fpr']:.4f}"
            )

    if not args.dev_only:
        print(f"\nWrote evaluation report to {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
