"""Tests for evaluation honesty in scripts/eval_sanctions.py and data/sanctions/eval_pairs.jsonl."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from aml_sanctions.config import DEFAULT_CONFIG_PATH, DEFAULT_PARQUET_PATH
from aml_sanctions.match import Hit
from scripts import eval_sanctions

REPO_ROOT = Path(__file__).resolve().parent.parent
PAIRS_PATH = REPO_ROOT / "data" / "sanctions" / "eval_pairs.jsonl"


def test_eval_pairs_have_zero_source_entity_leakage_between_dev_and_test():
    """Dev and test splits must have zero overlap in both positive targets and hard-negative source entities."""
    pairs = eval_sanctions.load_eval_pairs(PAIRS_PATH)
    assert len(pairs) >= 200

    # Must expose an explicit validator that enforces zero source-entity overlap
    eval_sanctions.validate_eval_pairs_no_leakage(pairs)

    split_entities: dict[str, set[tuple[str, str]]] = {"dev": set(), "test": set()}
    split_queries: dict[str, set[str]] = {"dev": set(), "test": set()}

    for p in pairs:
        split = p["split"]
        assert split in ("dev", "test")
        q_key = " ".join(p["query"].lower().split())
        split_queries[split].add(q_key)

        if p["is_match"]:
            assert p.get("expected_list") and p.get("expected_entry_id")
            split_entities[split].add((str(p["expected_list"]), str(p["expected_entry_id"])))
            for acc in p.get("acceptable_matches") or []:
                split_entities[split].add((str(acc["list"]), str(acc["entry_id"])))
        elif p["category"].startswith("hard_negative") or p["category"] == "dob_mismatch_negative":
            # Every hard negative MUST record the source entity it was constructed from
            assert p.get("source_list") and p.get("source_entry_id"), (
                f"Hard negative {p['id']} missing source_list/source_entry_id"
            )
            split_entities[split].add((str(p["source_list"]), str(p["source_entry_id"])))

    overlap_entities = split_entities["dev"] & split_entities["test"]
    assert overlap_entities == set(), f"Dev/test entity leakage detected: {overlap_entities}"
    overlap_queries = split_queries["dev"] & split_queries["test"]
    assert overlap_queries == set(), f"Dev/test query overlap detected: {overlap_queries}"


def test_eval_distinguishes_hit_precision_from_query_precision_and_uses_full_precision():
    """Per-hit precision must reflect extra spurious hits returned alongside a true hit."""
    pair_pos = {
        "id": "p1",
        "split": "test",
        "query": "TERIBERKA",
        "entity_type": "vessel",
        "dob": None,
        "is_match": True,
        "category": "exact",
        "expected_list": "OFAC_SDN",
        "expected_entry_id": "37058",
    }
    pair_neg = {
        "id": "n1",
        "split": "test",
        "query": "CLEAN NAME",
        "entity_type": "vessel",
        "dob": None,
        "is_match": False,
        "category": "common_en_company",
        "expected_list": None,
        "expected_entry_id": None,
    }
    # Two hits returned on positive query: 1 target + 1 extra hit; and 1 borderline hit below 0.93
    hits_pos = [
        Hit("OFAC_SDN", "37058", "vessel", "TERIBERKA", "TERIBERKA", False, 1.0, ()),
        Hit("OFAC_SDN", "37136", "vessel", "TERIBERKA", "TERIBERKA", False, 1.0, ()),
        Hit("OFAC_SDN", "99999", "vessel", "TERIBERKO", "TERIBERKO", False, 0.92996, ()),
    ]
    metrics = eval_sanctions.evaluate_at_threshold(
        [(pair_pos, hits_pos), (pair_neg, [])],
        threshold=0.93,
        include_errors=True,
    )
    # Query-level precision is 1.0 (1 TP query, 0 FP queries)
    assert metrics["query_precision"] == 1.0
    # Strict per-hit precision is 1/2 = 0.5 (2 hits >= 0.93, only 1 is expected target; 0.92996 is excluded!)
    assert metrics["total_hits_returned"] == 2
    assert metrics["relevant_hits_strict"] == 1
    assert metrics["extra_alerts_for_review"] == 1
    assert metrics["hit_precision_strict"] == pytest.approx(0.5)


def test_eval_report_records_snapshot_eval_and_config_sha256s(tmp_path: Path):
    """Evaluation report must bind results to immutable SHA-256 hashes of parquet, pairs, and config."""
    # Use a tiny valid 2-pair eval set to keep unit test fast
    mini_pairs = [
        {
            "id": "dev-1",
            "split": "dev",
            "query": "Hoàng Minh Quang",
            "entity_type": "individual",
            "dob": None,
            "is_match": True,
            "category": "diacritics_vn",
            "expected_list": "OFAC_SDN",
            "expected_entry_id": "57035",
        },
        {
            "id": "test-1",
            "split": "test",
            "query": "Nguyễn Quang Việt",
            "entity_type": "individual",
            "dob": None,
            "is_match": True,
            "category": "diacritics_vn",
            "expected_list": "OFAC_SDN",
            "expected_entry_id": "57058",
        },
    ]
    pairs_file = tmp_path / "mini_pairs.jsonl"
    pairs_file.write_text("\n".join(json.dumps(p) for p in mini_pairs) + "\n", encoding="utf-8")
    report_file = tmp_path / "report.json"

    report = eval_sanctions.run_evaluation(
        pairs_path=pairs_file,
        parquet_path=DEFAULT_PARQUET_PATH,
        config_path=DEFAULT_CONFIG_PATH,
        report_path=report_file,
        latency_rounds=1,
    )

    def _sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    assert report["snapshot"]["parquet_sha256"] == _sha(DEFAULT_PARQUET_PATH)
    assert report["eval_set"]["pairs_sha256"] == _sha(pairs_file)
    assert report["config"]["config_sha256"] == _sha(DEFAULT_CONFIG_PATH)


def _mini_pairs(tmp_path: Path) -> Path:
    rows = [{"id": f"{split}-1", "split": split, "query": q, "entity_type": "individual", "dob": None, "is_match": True,
             "category": "diacritics_vn", "expected_list": "OFAC_SDN", "expected_entry_id": eid}
            for split, q, eid in (("dev", "Hoàng Minh Quang", "57035"), ("test", "Nguyễn Quang Việt", "57058"))]
    f = tmp_path / "pairs.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return f


def test_dev_only_never_screens_a_test_query(tmp_path: Path, monkeypatch):
    seen = []
    real = eval_sanctions.SanctionsScreener.screen
    monkeypatch.setattr(eval_sanctions.SanctionsScreener, "screen",
                        lambda self, name, **kw: (seen.append(name), real(self, name, **kw))[1])
    report = eval_sanctions.run_evaluation(pairs_path=_mini_pairs(tmp_path), report_path=None, latency_rounds=1, dev_only=True)
    assert set(seen) == {"Hoàng Minh Quang"}
    assert set(report["splits"]) == {"dev"} and report["latency_ms"]["measured_calls"] == 1


def test_a_snapshot_that_does_not_match_its_manifest_is_not_evaluated(tmp_path: Path):
    import shutil

    parquet = tmp_path / "entries.parquet"
    shutil.copyfile(DEFAULT_PARQUET_PATH, parquet)
    (tmp_path / "manifest.json").write_text(json.dumps({"snapshot_id": "other", "parquet_sha256": "0" * 64}), encoding="utf-8")
    with pytest.raises(ValueError, match="manifest"):
        eval_sanctions.run_evaluation(pairs_path=_mini_pairs(tmp_path), parquet_path=parquet, report_path=None, latency_rounds=1)


def test_an_input_that_changes_while_measuring_stops_the_evaluation(tmp_path: Path, monkeypatch):
    pairs = _mini_pairs(tmp_path)
    real = eval_sanctions.evaluate_at_threshold

    def edit_then_evaluate(*args, **kwargs):
        pairs.write_text(pairs.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        return real(*args, **kwargs)

    monkeypatch.setattr(eval_sanctions, "evaluate_at_threshold", edit_then_evaluate)
    report = tmp_path / "report.json"
    with pytest.raises(RuntimeError, match="changed"):
        eval_sanctions.run_evaluation(pairs_path=pairs, report_path=report, latency_rounds=1)
    assert not report.exists()
