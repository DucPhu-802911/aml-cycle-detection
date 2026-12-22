"""In-memory DuckDB SQL implementations of the three label-free AML typology detectors.

Parity with the Spark research pipeline:
  1. Round-trip cycles (pipeline/cycles.py):
     - 2-hop: e1 -> e2 with e1.dst == e2.src, e2.dst == e1.src, 0 <= ts2 - ts1 <= window_hours,
       tx_id1 != tx_id2. Deduplicated by sorted [tx_id1, tx_id2].
     - 3-hop: open 2-hop (e2.dst != e1.src) joined to e3 with e2.dst == e3.src, e3.dst == e1.src,
       0 <= ts3 - ts2 <= window_hours, all 3 tx_ids distinct. Deduplicated by sorted [tx_id1, tx_id2, tx_id3].
     - Self-transfers (src == dst) and hub accounts (degree > hub_threshold) are excluded,
       matching pipeline/clean.py layers L5 and L6.
  2. Fan-out (pipeline/typologies.py):
     - ACH transactions only (payment_format == 'ACH' after canonicalization against PAYMENT_FORMATS).
     - Account sending ACH to >= fan_out_min_peers (5) distinct recipients within a local day.
  3. Pass-through / gather-scatter (pipeline/typologies.py):
     - ACH transactions only.
     - Account receiving ACH from >= pass_through_min_in (3) distinct senders AND sending ACH to
       >= pass_through_min_out (2) distinct recipients within the same local day.

Unknown currencies are never converted at 1.0: they are skipped and counted.
Rows with payment formats other than ACH are skipped by the ACH rules and counted.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

import duckdb

from .config import (
    DetectionConfig,
    currency_to_usd_rate,
    normalize_payment_format,
    resolve_local_tz,
)

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_EPOCH_NAIVE = datetime(1970, 1, 1)
_CENT = Decimal("0.01")


def _usd(value: float) -> float:
    """Round a USD amount to cents half-up, like Spark's ``F.round(col, 2)`` in pipeline/typologies.py.

    Python's ``round`` rounds the binary double half-to-even (``round(2.675, 2) == 2.67``); Spark
    rounds the double's shortest decimal form half-up (2.68). ``repr`` gives that shortest form.
    """
    return float(Decimal(repr(float(value))).quantize(_CENT, rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class CycleDetection:
    hops: int
    cycle_key: tuple[str, ...]
    origin_account: str
    accounts: tuple[str, ...]
    tx_ids: tuple[str, ...]
    tx_amounts_usd: dict[str, float]
    total_amount_usd: float
    max_gap_hours: float
    start_ts: str
    end_ts: str


@dataclass(frozen=True)
class FanOutDetection:
    account: str
    day: str
    out_peers: int
    tx_count: int
    amount_usd: float
    tx_ids: tuple[str, ...]
    tx_amounts_usd: dict[str, float]
    start_ts: str
    end_ts: str


@dataclass(frozen=True)
class PassThroughDetection:
    account: str
    day: str
    in_peers: int
    out_peers: int
    in_tx_count: int
    out_tx_count: int
    tx_count: int
    in_amount_usd: float
    out_amount_usd: float
    amount_usd: float
    tx_ids: tuple[str, ...]
    tx_amounts_usd: dict[str, float]
    start_ts: str
    end_ts: str


@dataclass(frozen=True)
class DetectionStats:
    rows_read: int = 0
    rows_valid: int = 0
    rows_skipped: int = 0
    skipped_unknown_currency: int = 0
    skipped_invalid: int = 0
    skipped_self_transfer: int = 0
    skipped_hub_rows: int = 0
    skipped_non_ach: int = 0
    skipped_unsupported_format: int = 0
    hub_accounts: tuple[str, ...] = ()
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rows_read": self.rows_read,
            "rows_valid": self.rows_valid,
            "rows_skipped": self.rows_skipped,
            "skipped_unknown_currency": self.skipped_unknown_currency,
            "skipped_invalid": self.skipped_invalid,
            "skipped_self_transfer": self.skipped_self_transfer,
            "skipped_hub_rows": self.skipped_hub_rows,
            "skipped_non_ach": self.skipped_non_ach,
            "skipped_unsupported_format": self.skipped_unsupported_format,
            "hub_account_count": len(self.hub_accounts),
            "elapsed_ms": round(self.elapsed_ms, 2),
        }


@dataclass(frozen=True)
class DetectionResult:
    cycles: list[CycleDetection] = field(default_factory=list)
    fan_out: list[FanOutDetection] = field(default_factory=list)
    pass_through: list[PassThroughDetection] = field(default_factory=list)
    stats: DetectionStats = field(default_factory=DetectionStats)

    @property
    def total_detections(self) -> int:
        return len(self.cycles) + len(self.fan_out) + len(self.pass_through)


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _to_epoch_us_and_local_day(ts: datetime, tz: ZoneInfo) -> tuple[int, str, str]:
    if ts.tzinfo is not None:
        utc_ts = ts.astimezone(timezone.utc)
        delta = utc_ts - _EPOCH_UTC
        epoch_us = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
        local_day = utc_ts.astimezone(tz).strftime("%Y-%m-%d")
        ts_iso = utc_ts.isoformat()
    else:
        delta = ts - _EPOCH_NAIVE
        epoch_us = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
        local_day = ts.strftime("%Y-%m-%d")
        ts_iso = ts.isoformat()
    return epoch_us, local_day, ts_iso


def _parse_positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value).strip()) if not isinstance(value, Decimal) else value
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    f = float(dec)
    if not math.isfinite(f) or f <= 0:
        return None
    return f


def _prepare_edges(
    rows: Sequence[Mapping[str, Any]],
    tz: ZoneInfo,
) -> tuple[dict[str, list[Any]], dict[str, int]]:
    """Validate, convert currencies via FX_TO_USD, and build columnar arrays for DuckDB."""
    tx_ids: list[str] = []
    srcs: list[str] = []
    dsts: list[str] = []
    ts_epochs: list[int] = []
    ts_isos: list[str] = []
    local_days: list[str] = []
    amounts_usd: list[float] = []
    formats: list[str | None] = []
    is_achs: list[bool] = []
    is_supported_fmts: list[bool] = []

    counts = {
        "rows_read": len(rows),
        "skipped_unknown_currency": 0,
        "skipped_invalid": 0,
        "skipped_self_transfer": 0,
    }
    seen_ids: set[str] = set()

    for row in rows:
        raw_id = row.get("external_id")
        if raw_id is None:
            raw_id = row.get("tx_id")
        raw_src = row.get("from_account")
        if raw_src is None:
            raw_src = row.get("src")
        raw_dst = row.get("to_account")
        if raw_dst is None:
            raw_dst = row.get("dst")
        raw_ts = row.get("ts")
        raw_amount = row.get("amount")
        if raw_amount is None:
            raw_amount = row.get("amount_paid")
        raw_cur = row.get("currency")
        if raw_cur is None:
            raw_cur = row.get("currency_paid")
        raw_cur_recv = row.get("currency_received")
        raw_fmt = row.get("payment_format")

        if raw_id is None or raw_src is None or raw_dst is None:
            counts["skipped_invalid"] += 1
            continue
        # Keep ids and accounts exactly as stored: the schema only trims plain
        # spaces, so "tx" and "tx\t" are distinct rows and must stay distinct.
        tx_id = str(raw_id)
        src = str(raw_src)
        dst = str(raw_dst)
        if not tx_id.strip() or not src.strip() or not dst.strip() or tx_id in seen_ids:
            counts["skipped_invalid"] += 1
            continue

        ts = _parse_ts(raw_ts)
        amount = _parse_positive_float(raw_amount)
        if ts is None or amount is None:
            counts["skipped_invalid"] += 1
            continue

        rate = currency_to_usd_rate(str(raw_cur) if raw_cur is not None else None)
        if rate is None:
            counts["skipped_unknown_currency"] += 1
            continue
        if raw_cur_recv is not None and str(raw_cur_recv).strip() != "":
            if currency_to_usd_rate(str(raw_cur_recv)) is None:
                counts["skipped_unknown_currency"] += 1
                continue

        if src == dst:
            counts["skipped_self_transfer"] += 1
            continue

        seen_ids.add(tx_id)
        epoch_us, local_day, ts_iso = _to_epoch_us_and_local_day(ts, tz)
        canonical_fmt = normalize_payment_format(str(raw_fmt) if raw_fmt is not None else None)

        tx_ids.append(tx_id)
        srcs.append(src)
        dsts.append(dst)
        ts_epochs.append(epoch_us)
        ts_isos.append(ts_iso)
        local_days.append(local_day)
        amounts_usd.append(amount * rate)
        formats.append(canonical_fmt)
        is_achs.append(canonical_fmt == "ACH")
        is_supported_fmts.append(canonical_fmt is not None)

    columns = {
        "tx_id": tx_ids,
        "src": srcs,
        "dst": dsts,
        "ts_epoch_us": ts_epochs,
        "ts_iso": ts_isos,
        "local_day": local_days,
        "amount_usd": amounts_usd,
        "payment_format": formats,
        "is_ach": is_achs,
        "is_supported_fmt": is_supported_fmts,
    }
    return columns, counts


def _load_edges_table(
    con: duckdb.DuckDBPyConnection,
    columns: dict[str, list[Any]],
    hub_threshold: int | None,
) -> tuple[int, int, int, int, tuple[str, ...]]:
    """Load prepared columns into TEMP TABLE _edges, applying optional hub filter.

    Returns (rows_valid, skipped_hub_rows, skipped_non_ach, skipped_unsupported_format, hub_accounts).
    """
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _raw_edges (
            tx_id VARCHAR,
            src VARCHAR,
            dst VARCHAR,
            ts_epoch_us BIGINT,
            ts_iso VARCHAR,
            local_day VARCHAR,
            amount_usd DOUBLE,
            payment_format VARCHAR,
            is_ach BOOLEAN,
            is_supported_fmt BOOLEAN
        )
        """
    )
    if columns["tx_id"]:
        con.execute(
            """
            INSERT INTO _raw_edges
            SELECT
                unnest($tx_id)::VARCHAR,
                unnest($src)::VARCHAR,
                unnest($dst)::VARCHAR,
                unnest($ts_epoch_us)::BIGINT,
                unnest($ts_iso)::VARCHAR,
                unnest($local_day)::VARCHAR,
                unnest($amount_usd)::DOUBLE,
                unnest($payment_format)::VARCHAR,
                unnest($is_ach)::BOOLEAN,
                unnest($is_supported_fmt)::BOOLEAN
            """,
            columns,
        )

    hub_accounts: tuple[str, ...] = ()
    skipped_hub_rows = 0
    if hub_threshold is not None and hub_threshold > 0 and columns["tx_id"]:
        con.execute(
            """
            CREATE OR REPLACE TEMP TABLE _hubs AS
            WITH deg AS (
                SELECT acc, COUNT(*)::BIGINT AS total_deg
                FROM (
                    SELECT src AS acc FROM _raw_edges
                    UNION ALL
                    SELECT dst AS acc FROM _raw_edges
                )
                GROUP BY acc
            )
            SELECT acc FROM deg WHERE total_deg > ? ORDER BY acc
            """,
            [hub_threshold],
        )
        hub_accounts = tuple(r[0] for r in con.execute("SELECT acc FROM _hubs").fetchall())
        if hub_accounts:
            con.execute(
                """
                CREATE OR REPLACE TEMP TABLE _edges AS
                SELECT e.*
                FROM _raw_edges e
                ANTI JOIN _hubs h1 ON h1.acc = e.src
                ANTI JOIN _hubs h2 ON h2.acc = e.dst
                """
            )
            raw_cnt = con.execute("SELECT COUNT(*) FROM _raw_edges").fetchone()[0]
            edge_cnt = con.execute("SELECT COUNT(*) FROM _edges").fetchone()[0]
            skipped_hub_rows = int(raw_cnt - edge_cnt)
        else:
            con.execute("CREATE OR REPLACE TEMP TABLE _edges AS SELECT * FROM _raw_edges")
        con.execute("DROP TABLE IF EXISTS _hubs")
    else:
        con.execute("CREATE OR REPLACE TEMP TABLE _edges AS SELECT * FROM _raw_edges")

    con.execute("DROP TABLE IF EXISTS _raw_edges")

    rows_valid, skipped_non_ach, skipped_unsupported = con.execute(
        """
        SELECT
            COUNT(*)::BIGINT,
            COALESCE(SUM(CASE WHEN NOT is_ach THEN 1 ELSE 0 END), 0)::BIGINT,
            COALESCE(SUM(CASE WHEN NOT is_supported_fmt THEN 1 ELSE 0 END), 0)::BIGINT
        FROM _edges
        """
    ).fetchone()
    return (
        int(rows_valid),
        int(skipped_hub_rows),
        int(skipped_non_ach),
        int(skipped_unsupported),
        hub_accounts,
    )


def _query_cycles(con: duckdb.DuckDBPyConnection, window_hours: int) -> list[CycleDetection]:
    window_us = int(window_hours) * 3_600_000_000

    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _paths2 AS
        SELECT
            e1.tx_id AS tx_id1, e1.src AS src1, e1.dst AS dst1,
            e1.ts_epoch_us AS ts1, e1.ts_iso AS ts_iso1, e1.amount_usd AS amt1,
            e2.tx_id AS tx_id2, e2.src AS src2, e2.dst AS dst2,
            e2.ts_epoch_us AS ts2, e2.ts_iso AS ts_iso2, e2.amount_usd AS amt2
        FROM _edges e1
        JOIN _edges e2
          ON e1.dst = e2.src
         AND e2.ts_epoch_us >= e1.ts_epoch_us
         AND e2.ts_epoch_us <= e1.ts_epoch_us + ?
         AND e1.tx_id <> e2.tx_id
        """,
        [window_us],
    )

    c2_rows = con.execute(
        """
        SELECT
            list_sort([tx_id1, tx_id2]) AS cycle_key,
            src1, dst1,
            tx_id1, ts_iso1, amt1,
            tx_id2, ts_iso2, amt2,
            (ts2 - ts1) / 3600000000.0 AS max_gap_h
        FROM _paths2
        WHERE dst2 = src1
        QUALIFY ROW_NUMBER() OVER (
            PARTITION BY list_sort([tx_id1, tx_id2])
            ORDER BY ts1, tx_id1, ts2, tx_id2
        ) = 1
        ORDER BY ts1, cycle_key
        """
    ).fetchall()

    c3_rows = con.execute(
        """
        SELECT
            list_sort([p.tx_id1, p.tx_id2, e3.tx_id]) AS cycle_key,
            p.src1, p.dst1, p.dst2,
            p.tx_id1, p.ts_iso1, p.amt1,
            p.tx_id2, p.ts_iso2, p.amt2,
            e3.tx_id AS tx_id3, e3.ts_iso AS ts_iso3, e3.amount_usd AS amt3,
            greatest(p.ts2 - p.ts1, e3.ts_epoch_us - p.ts2) / 3600000000.0 AS max_gap_h
        FROM _paths2 p
        JOIN _edges e3
          ON p.dst2 = e3.src
         AND e3.dst = p.src1
         AND e3.ts_epoch_us >= p.ts2
         AND e3.ts_epoch_us <= p.ts2 + ?
         AND e3.tx_id <> p.tx_id1
         AND e3.tx_id <> p.tx_id2
        WHERE p.dst2 <> p.src1
        QUALIFY ROW_NUMBER() OVER (
            PARTITION BY list_sort([p.tx_id1, p.tx_id2, e3.tx_id])
            ORDER BY p.ts1, p.tx_id1, p.ts2, p.tx_id2, e3.ts_epoch_us, e3.tx_id
        ) = 1
        ORDER BY p.ts1, cycle_key
        """,
        [window_us],
    ).fetchall()

    con.execute("DROP TABLE IF EXISTS _paths2")

    detections: list[CycleDetection] = []
    for cycle_key, src1, dst1, tx1, ts_iso1, amt1, tx2, ts_iso2, amt2, max_gap_h in c2_rows:
        sorted_ids = tuple(cycle_key)
        tx_amounts = {
            tx1: _usd(float(amt1)),
            tx2: _usd(float(amt2)),
        }
        detections.append(
            CycleDetection(
                hops=2,
                cycle_key=sorted_ids,
                origin_account=src1,
                accounts=(src1, dst1, src1),
                tx_ids=sorted_ids,
                tx_amounts_usd={k: tx_amounts[k] for k in sorted_ids},
                total_amount_usd=_usd(float(amt1) + float(amt2)),
                max_gap_hours=round(float(max_gap_h), 6),
                start_ts=ts_iso1,
                end_ts=ts_iso2,
            )
        )

    for (
        cycle_key,
        src1,
        dst1,
        dst2,
        tx1,
        ts_iso1,
        amt1,
        tx2,
        ts_iso2,
        amt2,
        tx3,
        ts_iso3,
        amt3,
        max_gap_h,
    ) in c3_rows:
        sorted_ids = tuple(cycle_key)
        tx_amounts = {
            tx1: _usd(float(amt1)),
            tx2: _usd(float(amt2)),
            tx3: _usd(float(amt3)),
        }
        detections.append(
            CycleDetection(
                hops=3,
                cycle_key=sorted_ids,
                origin_account=src1,
                accounts=(src1, dst1, dst2, src1),
                tx_ids=sorted_ids,
                tx_amounts_usd={k: tx_amounts[k] for k in sorted_ids},
                total_amount_usd=_usd(float(amt1) + float(amt2) + float(amt3)),
                max_gap_hours=round(float(max_gap_h), 6),
                start_ts=ts_iso1,
                end_ts=ts_iso3,
            )
        )
    return detections


def _query_typologies(
    con: duckdb.DuckDBPyConnection,
    fan_out_min_peers: int,
    pass_through_min_in: int,
    pass_through_min_out: int,
) -> tuple[list[FanOutDetection], list[PassThroughDetection]]:
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _ach_out AS
        SELECT
            src AS account,
            local_day AS day,
            COUNT(DISTINCT dst)::BIGINT AS out_peers,
            COUNT(*)::BIGINT AS out_tx,
            SUM(amount_usd)::DOUBLE AS out_usd,
            MIN(ts_epoch_us) AS out_start_us,
            MAX(ts_epoch_us) AS out_end_us,
            arg_min(ts_iso, ts_epoch_us) AS out_start_iso,
            arg_max(ts_iso, ts_epoch_us) AS out_end_iso,
            list(tx_id ORDER BY tx_id) AS out_tx_ids,
            list(amount_usd ORDER BY tx_id) AS out_tx_amts
        FROM _edges
        WHERE is_ach
        GROUP BY src, local_day
        """
    )

    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _ach_in AS
        SELECT
            dst AS account,
            local_day AS day,
            COUNT(DISTINCT src)::BIGINT AS in_peers,
            COUNT(*)::BIGINT AS in_tx,
            SUM(amount_usd)::DOUBLE AS in_usd,
            MIN(ts_epoch_us) AS in_start_us,
            MAX(ts_epoch_us) AS in_end_us,
            arg_min(ts_iso, ts_epoch_us) AS in_start_iso,
            arg_max(ts_iso, ts_epoch_us) AS in_end_iso,
            list(tx_id ORDER BY tx_id) AS in_tx_ids,
            list(amount_usd ORDER BY tx_id) AS in_tx_amts
        FROM _edges
        WHERE is_ach
        GROUP BY dst, local_day
        """
    )

    fo_rows = con.execute(
        """
        SELECT
            account, day, out_peers, out_tx, out_usd,
            out_start_iso, out_end_iso, out_tx_ids, out_tx_amts
        FROM _ach_out
        WHERE out_peers >= ?
        ORDER BY day, account
        """,
        [fan_out_min_peers],
    ).fetchall()

    pt_rows = con.execute(
        """
        SELECT
            i.account, i.day,
            i.in_peers, o.out_peers,
            i.in_tx, o.out_tx,
            i.in_usd, o.out_usd,
            CASE WHEN i.in_start_us <= o.out_start_us THEN i.in_start_iso ELSE o.out_start_iso END AS start_iso,
            CASE WHEN i.in_end_us >= o.out_end_us THEN i.in_end_iso ELSE o.out_end_iso END AS end_iso,
            i.in_tx_ids, i.in_tx_amts,
            o.out_tx_ids, o.out_tx_amts
        FROM _ach_in i
        JOIN _ach_out o ON i.account = o.account AND i.day = o.day
        WHERE i.in_peers >= ? AND o.out_peers >= ?
        ORDER BY i.day, i.account
        """,
        [pass_through_min_in, pass_through_min_out],
    ).fetchall()

    con.execute("DROP TABLE IF EXISTS _ach_out")
    con.execute("DROP TABLE IF EXISTS _ach_in")

    fan_out: list[FanOutDetection] = []
    for account, day, out_peers, out_tx, out_usd, start_iso, end_iso, tx_ids, tx_amts in fo_rows:
        amts_map = {tid: _usd(float(amt)) for tid, amt in zip(tx_ids, tx_amts)}
        fan_out.append(
            FanOutDetection(
                account=account,
                day=day,
                out_peers=int(out_peers),
                tx_count=int(out_tx),
                amount_usd=_usd(float(out_usd)),
                tx_ids=tuple(tx_ids),
                tx_amounts_usd=amts_map,
                start_ts=start_iso,
                end_ts=end_iso,
            )
        )

    pass_through: list[PassThroughDetection] = []
    for (
        account,
        day,
        in_peers,
        out_peers,
        in_tx,
        out_tx,
        in_usd,
        out_usd,
        start_iso,
        end_iso,
        in_ids,
        in_amts,
        out_ids,
        out_amts,
    ) in pt_rows:
        combined: dict[str, float] = {}
        for tid, amt in zip(in_ids, in_amts):
            combined[tid] = _usd(float(amt))
        for tid, amt in zip(out_ids, out_amts):
            combined[tid] = _usd(float(amt))
        sorted_ids = tuple(sorted(combined))
        pass_through.append(
            PassThroughDetection(
                account=account,
                day=day,
                in_peers=int(in_peers),
                out_peers=int(out_peers),
                in_tx_count=int(in_tx),
                out_tx_count=int(out_tx),
                tx_count=int(in_tx) + int(out_tx),
                in_amount_usd=_usd(float(in_usd)),
                out_amount_usd=_usd(float(out_usd)),
                amount_usd=_usd(float(in_usd) + float(out_usd)),
                tx_ids=sorted_ids,
                tx_amounts_usd={k: combined[k] for k in sorted_ids},
                start_ts=start_iso,
                end_ts=end_iso,
            )
        )

    return fan_out, pass_through


def detect_all(
    rows: Sequence[Mapping[str, Any]],
    config: DetectionConfig | None = None,
) -> DetectionResult:
    """Run all three typology detectors in an in-memory DuckDB connection."""
    cfg = config or DetectionConfig()
    tz = resolve_local_tz(cfg.local_tz)
    t0 = time.perf_counter()

    columns, prep_counts = _prepare_edges(rows, tz)

    con = duckdb.connect(":memory:", config={"memory_limit": "512MB", "threads": 2})
    try:
        rows_valid, skipped_hub_rows, skipped_non_ach, skipped_unsupported, hub_accounts = (
            _load_edges_table(con, columns, cfg.hub_threshold)
        )
        if rows_valid > 0:
            cycles = _query_cycles(con, cfg.window_hours)
            fan_out, pass_through = _query_typologies(
                con,
                fan_out_min_peers=cfg.fan_out_min_peers,
                pass_through_min_in=cfg.pass_through_min_in,
                pass_through_min_out=cfg.pass_through_min_out,
            )
        else:
            cycles, fan_out, pass_through = [], [], []
    finally:
        con.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    rows_skipped = (
        prep_counts["skipped_unknown_currency"]
        + prep_counts["skipped_invalid"]
        + prep_counts["skipped_self_transfer"]
        + skipped_hub_rows
        + skipped_non_ach
    )
    stats = DetectionStats(
        rows_read=prep_counts["rows_read"],
        rows_valid=rows_valid,
        rows_skipped=rows_skipped,
        skipped_unknown_currency=prep_counts["skipped_unknown_currency"],
        skipped_invalid=prep_counts["skipped_invalid"],
        skipped_self_transfer=prep_counts["skipped_self_transfer"],
        skipped_hub_rows=skipped_hub_rows,
        skipped_non_ach=skipped_non_ach,
        skipped_unsupported_format=skipped_unsupported,
        hub_accounts=hub_accounts,
        elapsed_ms=elapsed_ms,
    )
    return DetectionResult(
        cycles=cycles,
        fan_out=fan_out,
        pass_through=pass_through,
        stats=stats,
    )


def detect_cycles(
    rows: Sequence[Mapping[str, Any]],
    window_hours: int = 24,
    hub_threshold: int | None = 1000,
    local_tz: str = "Asia/Ho_Chi_Minh",
) -> list[CycleDetection]:
    """Convenience helper running only the 2-hop and 3-hop round-trip cycle detector."""
    cfg = DetectionConfig(
        window_hours=window_hours,
        hub_threshold=hub_threshold,
        local_tz=local_tz,
    )
    return detect_all(rows, cfg).cycles


def detect_typologies(
    rows: Sequence[Mapping[str, Any]],
    fan_out_min_peers: int = 5,
    pass_through_min_in: int = 3,
    pass_through_min_out: int = 2,
    hub_threshold: int | None = 1000,
    local_tz: str = "Asia/Ho_Chi_Minh",
) -> tuple[list[FanOutDetection], list[PassThroughDetection]]:
    """Convenience helper running only the ACH Fan-Out and Pass-Through detectors."""
    cfg = DetectionConfig(
        fan_out_min_peers=fan_out_min_peers,
        pass_through_min_in=pass_through_min_in,
        pass_through_min_out=pass_through_min_out,
        hub_threshold=hub_threshold,
        local_tz=local_tz,
    )
    res = detect_all(rows, cfg)
    return res.fan_out, res.pass_through
