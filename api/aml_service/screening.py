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
_state: dict[str, Any] = {}  # {"key": (path, mtime_ns, size), "screener": ..., "manifest": ...}


def _snapshot_path() -> Path:
    from aml_sanctions.config import DEFAULT_PARQUET_PATH

    return Path(DEFAULT_PARQUET_PATH)


def snapshot():
    """(screener, manifest) loaded together from the same Parquet file.

    The manifest is the one embedded in that file, so the versions recorded for a batch always describe
    the data the matcher used. When the file is replaced (daily refresh), both are reloaded together.
    """
    from aml_sanctions.match import SanctionsScreener, snapshot_manifest

    path = _snapshot_path()
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _lock:
        if _state.get("key") != key:
            manifest = snapshot_manifest(path) or json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            _state.update(key=key, screener=SanctionsScreener.from_parquet(path), manifest=manifest)
        return _state["screener"], _state["manifest"]


def screener():
    return snapshot()[0]


def reset_screener() -> None:
    with _lock:
        _state.clear()


def list_versions(names_screened: int, hits_by_list: dict[str, int], manifest: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    m = manifest if manifest is not None else snapshot()[1]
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
    # Already screened (a replay, possibly after a snapshot refresh): report what was recorded, never a
    # re-screen with another snapshot.
    recorded = repo.call("aml_read_batch_screening", {"p_tenant_id": tenant_id, "p_batch_id": batch_id}) or []
    if recorded:
        return {"names_screened": max(int(r["names_screened"]) for r in recorded),
                "hits": sum(int(r["hits"]) for r in recorded), "alerts_created": 0, "already_screened": True,
                "list_versions": {r["list"]: r["version"] for r in recorded}}
    targets = [r for r in rows if r["external_id"] in inserted and r.get("counterparty_name")]
    s, manifest = snapshot()
    # Screen each distinct name once (a batch often repeats counterparties), then fan hits out to rows.
    hits_by_name = {name: s.screen(name) for name in {r["counterparty_name"] for r in targets}}
    alerts, hits_by_list = [], {}
    for r in targets:
        for h in hits_by_name[r["counterparty_name"]]:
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
    versions = list_versions(len(targets), hits_by_list, manifest)
    # Alerts and the version record in one database transaction; a batch already screened is kept as is.
    res = repo.call("aml_screen_commit", {"p_tenant_id": tenant_id, "p_batch_id": batch_id,
                                          "p_versions": versions, "p_alerts": alerts}) or {}
    return {"names_screened": len(targets), "hits": len(alerts), "alerts_created": len(res.get("created") or []),
            "already_screened": bool(res.get("already_screened")),
            "list_versions": {v["list"]: v["version"] for v in versions}}
