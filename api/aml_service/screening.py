"""Sanctions screening of ingested transactions (T3b): OFAC SDN + UN consolidated list.

For each newly stored row with a counterparty name, the name is screened with the committed snapshot
(aml_sanctions; threshold from config/sanctions.yml). Every hit becomes a deduplicated alert
(source='sanctions'). Per batch, the list versions that screened it are recorded with
aml_record_screening, also when nothing matched, so an auditor can see which versions screened any
batch. A failure (for example a snapshot that does not match its manifest) is raised after storage
and completed by replaying the batch.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from .repo import Repo

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = ROOT / "data" / "sanctions" / "manifest.json"
_RAW_FILE = {"OFAC_SDN": "sdn.csv", "UN": "consolidated.xml"}
_lock = threading.Lock()
_screener = None


def screener():
    global _screener
    with _lock:
        if _screener is None:
            from aml_sanctions.match import get_default_screener

            _screener = get_default_screener()
        return _screener


def reset_screener() -> None:
    global _screener
    with _lock:
        _screener = None


def list_versions(names_screened: int, hits_by_list: dict[str, int]) -> list[dict[str, Any]]:
    # The manifest embedded in the Parquet snapshot: the very file the matcher screens with, so the
    # recorded versions can never belong to another snapshot (manifest.json may lag after a refresh).
    from aml_sanctions.config import DEFAULT_PARQUET_PATH
    from aml_sanctions.match import snapshot_manifest

    m = snapshot_manifest(DEFAULT_PARQUET_PATH) or json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return [{
        "list": lst,
        "version": m["versions"][lst],
        "sha256": m["raw_file_sha256"][_RAW_FILE[lst]],
        "entry_count": m["counts_by_list"][lst],
        "fetched_at": m["built_at"],
        "names_screened": names_screened,
        "hits": hits_by_list.get(lst, 0),
    } for lst in ("OFAC_SDN", "UN")]


def screen_batch(repo: Repo, tenant_id: str, batch_id: str, rows: list[dict[str, Any]], inserted: set[str],
                 as_of: str) -> dict[str, Any]:
    targets = [r for r in rows if r["external_id"] in inserted and r.get("counterparty_name")]
    s = screener()
    alerts, hits_by_list = [], {}
    for r in targets:
        for h in s.screen(r["counterparty_name"]):
            hits_by_list[h.list] = hits_by_list.get(h.list, 0) + 1
            alerts.append({
                "source": "sanctions",
                "dedupe_key": f"sanctions:{r['external_id']}:{h.list}:{h.entry_id}",
                "account": r["from_account"],
                "tx_external_ids": [r["external_id"]],
                "score": round(float(h.score), 6),
                "severity": "high",
                "reasons": list(h.reasons),
                "evidence": {"list": h.list, "entry_id": h.entry_id, "listed_name": h.primary_name,
                             "matched_name": h.matched_name, "is_alias": h.is_alias,
                             "screened_name": r["counterparty_name"], "batch_id": batch_id},
                "as_of": as_of,
            })
    created: list[str] = []
    if alerts:
        created = list((repo.call("aml_upsert_alerts", {"p_tenant_id": tenant_id, "p_alerts": alerts}) or {}).get("created") or [])
    versions = list_versions(len(targets), hits_by_list)
    repo.call("aml_record_screening", {"p_tenant_id": tenant_id, "p_batch_id": batch_id, "p_versions": versions})
    return {"names_screened": len(targets), "hits": len(alerts), "alerts_created": len(created),
            "list_versions": {v["list"]: v["version"] for v in versions}}
