"""Sanctions screening of ingested transactions (T3b): OFAC SDN + UN consolidated list.

For each newly stored row with a counterparty name, the name is screened with the committed snapshot
(aml_sanctions; threshold from config/sanctions.yml). Every hit becomes a deduplicated alert
(source='sanctions'). Per batch, the list versions that screened it are recorded with
aml_record_screening, also when nothing matched, so an auditor can see which versions screened any
batch. A failure (for example a snapshot that does not match its manifest) is raised after storage
and completed by replaying the batch.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

from .repo import Repo

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = ROOT / "data" / "sanctions" / "manifest.json"
# Every raw source a list is built from: OFAC SDN aliases and addresses come from alt.csv and add.csv,
# so an alias-only update must give a new version identity.
_RAW_FILES = {"OFAC_SDN": ("sdn.csv", "alt.csv", "add.csv"), "UN": ("consolidated.xml",)}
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
    from aml_sanctions.match import SanctionsScreener, SnapshotIntegrityError, snapshot_manifest

    path = _snapshot_path()
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _lock:
        if _state.get("key") != key:
            # Copy the file once and read data and embedded manifest from that private copy: a refresh
            # that replaces the live file between two reads cannot pair data B with versions A.
            tmp_dir = tempfile.mkdtemp(prefix="aml_sanctions_")
            try:
                copy = Path(tmp_dir) / path.name
                shutil.copyfile(path, copy)
                manifest = snapshot_manifest(copy)
                if manifest is None:
                    # Older snapshot without an embedded manifest: the copy must be the file manifest.json
                    # describes, or the versions recorded for a batch would not describe the data used.
                    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
                    actual = hashlib.sha256(copy.read_bytes()).hexdigest()
                    if manifest.get("parquet_sha256") != actual:
                        raise SnapshotIntegrityError(
                            f"{path.name} (sha256 {actual[:12]}) does not match manifest.json; "
                            "the snapshot is mid-update or damaged")
                loaded = SanctionsScreener.from_parquet(copy)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            _state.update(key=key, screener=loaded, manifest=manifest, cache={})
        return _state["screener"], _state["manifest"]


def screener():
    return snapshot()[0]


def reset_screener() -> None:
    with _lock:
        _state.clear()


def list_content_sha256(manifest: dict[str, Any], lst: str) -> str:
    """Identity of one list's content: the SHA-256 of its single raw file, or of every raw file it is built from."""
    files = _RAW_FILES[lst]
    hashes = manifest["raw_file_sha256"]
    if len(files) == 1:
        return hashes[files[0]]
    joined = "\n".join(f"{name}:{hashes[name]}" for name in files if name in hashes)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def list_versions(names_screened: int, hits_by_list: dict[str, int], manifest: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    m = manifest if manifest is not None else snapshot()[1]
    return [{
        "list": lst,
        "version": m["versions"][lst],
        "sha256": list_content_sha256(m, lst),
        "entry_count": m["counts_by_list"][lst],
        "fetched_at": m["built_at"],
        "names_screened": names_screened,
        "hits": hits_by_list.get(lst, 0),
    } for lst in ("OFAC_SDN", "UN")]


_CACHE_MAX = 100_000


def _cache_for(s):
    """The cache of snapshot `s`, read together with the screener under the lock: a snapshot swap between
    two unlocked reads could otherwise hand snapshot B's cache to a caller holding snapshot A."""
    with _lock:
        return _state.get("cache") if _state.get("screener") is s else None


def _screen_cached(s, name: str):
    """Results of one snapshot for a name: counterparties repeat across batches. The cache belongs to the
    snapshot it was filled with and is replaced together with it."""
    cache = _cache_for(s)
    if cache is None:
        return s.screen(name)
    hit = cache.get(name)
    if hit is None:
        hit = tuple(s.screen(name))
        if len(cache) >= _CACHE_MAX:
            cache.clear()
        cache[name] = hit
    return hit


def _screen_names(s, names) -> dict[str, tuple]:
    """Hits for each distinct name, with the snapshot's cache: names already cached are not screened again,
    the rest are screened together with ``screen_many`` (identical to one ``screen`` call per name)."""
    names = list(dict.fromkeys(names))
    many = getattr(s, "screen_many", None) or (lambda ns: [s.screen(n) for n in ns])
    cache = _cache_for(s)
    if cache is None:
        return {name: tuple(hits) for name, hits in zip(names, many(names))}
    out: dict[str, tuple] = {}
    missing: list[str] = []
    for name in names:
        hit = cache.get(name)
        if hit is None:
            missing.append(name)
        else:
            out[name] = hit
    if missing:
        for name, hits in zip(missing, many(missing)):
            hit = tuple(hits)
            if len(cache) >= _CACHE_MAX:
                cache.clear()
            cache[name] = hit
            out[name] = hit
    return out


def _recorded(repo: Repo, tenant_id: str, batch_id: str) -> dict[str, Any] | None:
    rows = repo.call("aml_read_batch_screening", {"p_tenant_id": tenant_id, "p_batch_id": batch_id}) or []
    if not rows:
        return None
    return {"names_screened": max(int(r["names_screened"]) for r in rows),
            "hits": sum(int(r["hits"]) for r in rows), "alerts_created": 0, "already_screened": True,
            "list_versions": {r["list"]: r["version"] for r in rows}}


def screen_batch(repo: Repo, tenant_id: str, batch_id: str, rows: list[dict[str, Any]], inserted: set[str],
                 as_of: str) -> dict[str, Any]:
    # Already screened (a replay, possibly after a snapshot refresh): report what was recorded, never a
    # re-screen with another snapshot.
    recorded = _recorded(repo, tenant_id, batch_id)
    if recorded is not None:
        return recorded
    targets = [r for r in rows if r["external_id"] in inserted and r.get("counterparty_name")]
    s, manifest = snapshot()
    # Screen each distinct name once (a batch often repeats counterparties), then fan hits out to rows.
    hits_by_name = _screen_names(s, (r["counterparty_name"] for r in targets))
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
    if res.get("already_screened"):
        # A concurrent request committed first (possibly with another snapshot): its record is the truth.
        recorded = _recorded(repo, tenant_id, batch_id)
        if recorded is not None:
            return recorded
    return {"names_screened": len(targets), "hits": len(alerts), "alerts_created": len(res.get("created") or []),
            "already_screened": bool(res.get("already_screened")),
            "list_versions": {v["list"]: v["version"] for v in versions}}
