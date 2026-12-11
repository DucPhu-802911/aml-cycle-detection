"""Single source of truth for cycle risk scoring (PIT trailing 7d closed cycles vs whole-period batch).

Point-in-time (PIT) semantics:
  A cycle is only knowable once its final transaction occurs (end_ts). Therefore, when scoring
  a cycle at time t = cycle.end_ts, the trailing 7-day repeat count may include only cycles b
  that have ALREADY CLOSED within [t - 7 days, t]:
      b.end_ts <= a.end_ts AND b.end_ts >= a.end_ts - INTERVAL 7 DAYS

Both `pipeline/marts.py` and `api/service.py` import this module so rule thresholds, point weights,
band cutoffs, and score-mode column selection never diverge.
"""
from __future__ import annotations

from typing import Literal

ScoreMode = Literal["pit", "batch"]

DEFAULT_SCORE_MODE: ScoreMode = "pit"
PIT_WINDOW_DAYS: int = 7
REPEAT_MIN_CYCLES: int = 4
PTS_REPEAT: int = 45
PTS_ACH: int = 30
PTS_THREE_HOPS: int = 15
PTS_FAST: int = 10
FAST_DURATION_HOURS: float = 8.0
BAND_HIGH: int = 75
BAND_MEDIUM: int = 45

SCORE_COLUMNS: dict[ScoreMode, str] = {
    "pit": "risk_score_pit",
    "batch": "risk_score_batch",
}

REPEAT_COUNT_COLUMNS: dict[ScoreMode, str] = {
    "pit": "account_cycles_pit",
    "batch": "account_cycles_batch",
}


def score_column(mode: str = DEFAULT_SCORE_MODE) -> str:
    """Return the canonical cycle risk score column name for the given mode ('pit' or 'batch')."""
    if mode not in SCORE_COLUMNS:
        raise ValueError(f"Unknown score mode {mode!r}; expected one of {tuple(SCORE_COLUMNS)}")
    return SCORE_COLUMNS[mode]  # type: ignore[index]


def repeat_count_column(mode: str = DEFAULT_SCORE_MODE) -> str:
    """Return the canonical account repeat-cycle count column name for the given mode."""
    if mode not in REPEAT_COUNT_COLUMNS:
        raise ValueError(f"Unknown score mode {mode!r}; expected one of {tuple(REPEAT_COUNT_COLUMNS)}")
    return REPEAT_COUNT_COLUMNS[mode]  # type: ignore[index]


def score_band(score: int | float) -> str:
    if score >= BAND_HIGH:
        return "High"
    if score >= BAND_MEDIUM:
        return "Medium"
    return "Low"


def score_cycle(account_cycles: int, has_ach: bool, hops: int, duration_h: float) -> dict:
    """Pure-Python reference implementation of the 4-rule additive cycle risk score."""
    pts_repeat = PTS_REPEAT if account_cycles >= REPEAT_MIN_CYCLES else 0
    pts_ach = PTS_ACH if has_ach else 0
    pts_three_hops = PTS_THREE_HOPS if hops == 3 else 0
    pts_fast = PTS_FAST if duration_h < FAST_DURATION_HOURS else 0
    total = pts_repeat + pts_ach + pts_three_hops + pts_fast
    return {
        "pts_repeat": pts_repeat,
        "pts_ach": pts_ach,
        "pts_three_hops": pts_three_hops,
        "pts_fast": pts_fast,
        "score": total,
        "band": score_band(total),
    }


def scoring_rules_metadata(mode: ScoreMode = DEFAULT_SCORE_MODE) -> list[dict]:
    """Rule descriptions & point weights served to the UI from the same constants used in SQL."""
    window_note = (
        f"trailing {PIT_WINDOW_DAYS}d closed cycles, end_ts <= t"
        if mode == "pit"
        else "whole-period batch, 18 days"
    )
    return [
        {
            "key": "repeat",
            "rule": f"An account in this cycle is part of {REPEAT_MIN_CYCLES}+ cycles ({window_note})",
            "points": PTS_REPEAT,
        },
        {"key": "ach", "rule": "Uses ACH payments", "points": PTS_ACH},
        {"key": "hops", "rule": "Three-hop cycle", "points": PTS_THREE_HOPS},
        {"key": "fast", "rule": f"Money returns in under {int(FAST_DURATION_HOURS)} hours", "points": PTS_FAST},
    ]


def score_cycles_sql(window_hours: int = 24) -> str:
    """Generate the DuckDB SQL that scores the `cycles` table with both PIT and Batch scores.

    PIT counts only 24h cycles `b` sharing an account with `a` that have already closed at or
    before `a.end_ts` within the trailing `PIT_WINDOW_DAYS` days.
    """
    return f"""
CREATE OR REPLACE TABLE cycles AS
WITH base AS (SELECT * FROM cycles WHERE max_gap_h <= {window_hours}),
acc_batch AS (
    SELECT acc, count(DISTINCT cycle_key) AS n
    FROM (SELECT unnest(path) AS acc, cycle_key FROM base) GROUP BY acc
),
member_batch AS (
    SELECT c.cycle_key, coalesce(max(a.n), 0) AS account_cycles_batch
    FROM (SELECT cycle_key, unnest(path) AS acc FROM cycles) c
    LEFT JOIN acc_batch a USING (acc) GROUP BY c.cycle_key
),
c24_acc AS (
    SELECT cycle_key, end_ts, unnest(path) AS acc FROM base
),
all_acc AS (
    SELECT cycle_key, end_ts, unnest(path) AS acc FROM cycles
),
pit_counts AS (
    SELECT a.cycle_key, a.acc, count(DISTINCT b.cycle_key) AS n_pit
    FROM all_acc a
    LEFT JOIN c24_acc b
      ON b.acc = a.acc
     AND b.end_ts <= a.end_ts
     AND b.end_ts >= a.end_ts - INTERVAL {PIT_WINDOW_DAYS} DAYS
    GROUP BY a.cycle_key, a.acc
),
member_pit AS (
    SELECT cycle_key, coalesce(max(n_pit), 0) AS account_cycles_pit
    FROM pit_counts GROUP BY cycle_key
),
scored AS (
    SELECT c.*,
           mb.account_cycles_batch,
           mp.account_cycles_pit,
           CASE WHEN mb.account_cycles_batch >= {REPEAT_MIN_CYCLES} THEN {PTS_REPEAT} ELSE 0 END AS pts_repeat_batch,
           CASE WHEN mp.account_cycles_pit >= {REPEAT_MIN_CYCLES} THEN {PTS_REPEAT} ELSE 0 END   AS pts_repeat_pit,
           CASE WHEN list_contains(c.payment_formats, 'ACH') THEN {PTS_ACH} ELSE 0 END           AS pts_ach,
           CASE WHEN c.hops = 3 THEN {PTS_THREE_HOPS} ELSE 0 END                                 AS pts_three_hops,
           CASE WHEN c.duration_h < {FAST_DURATION_HOURS} THEN {PTS_FAST} ELSE 0 END             AS pts_fast
    FROM cycles c
    JOIN member_batch mb USING (cycle_key)
    JOIN member_pit mp USING (cycle_key)
)
SELECT * EXCLUDE (laundering_steps, is_laundering, pattern_types),
       pts_repeat_batch + pts_ach + pts_three_hops + pts_fast AS risk_score_batch,
       pts_repeat_pit + pts_ach + pts_three_hops + pts_fast   AS risk_score_pit,
       laundering_steps, is_laundering, pattern_types
FROM scored ORDER BY start_ts
"""
