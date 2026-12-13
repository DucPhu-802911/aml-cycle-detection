"""Pipeline parameters. Defaults reproduce the original course project (RT04)."""
import argparse
from dataclasses import dataclass, field
import os
from pathlib import Path

RAW_DATA_DIR_ENV = "AML_RAW_DATA_DIR"
RAW_TRANSACTIONS_FILE = "HI-Small_Trans.csv"
RAW_ACCOUNTS_FILE = "HI-Small_accounts.csv"
RAW_PATTERNS_FILE = "HI-Small_Patterns.txt"


def raw_data_dir(override: str | None = None) -> str:
    """Resolve the read-only raw HI-Small directory from CLI override or AML_RAW_DATA_DIR."""
    return override or os.environ.get(RAW_DATA_DIR_ENV) or "data/raw"


def raw_file_paths(raw_dir: str | None = None) -> dict[str, str]:
    base = raw_data_dir(raw_dir)
    return {
        "transactions": os.path.join(base, RAW_TRANSACTIONS_FILE),
        "accounts": os.path.join(base, RAW_ACCOUNTS_FILE),
        "patterns": os.path.join(base, RAW_PATTERNS_FILE),
    }


RAW_COLUMNS = [
    "Timestamp", "From Bank", "From Account", "To Bank", "To Account",
    "Amount Received", "Receiving Currency", "Amount Paid",
    "Payment Currency", "Payment Format", "Is Laundering",
]

# Empirically derived from cross-currency transactions in the IBM AMLworld HI-Small simulator
# (median Amount Received / Amount Paid where Receiving Currency == 'US Dollar').
# Append-only order: existing 15 indices (0..14) are frozen for the trained LightGBM model.
FX_TO_USD: dict[str, float] = {
    "US Dollar": 1.0,
    "Euro": 1.1718,
    "UK Pound": 1.2917,
    "Swiss Franc": 1.0929,
    "Canadian Dollar": 0.7580,
    "Australian Dollar": 0.7078,
    "Shekel": 0.2961,
    "Saudi Riyal": 0.2666,
    "Brazil Real": 0.1771,
    "Yuan": 0.1493,
    "Mexican Peso": 0.0473,
    "Rupee": 0.0136,
    "Ruble": 0.0129,
    "Yen": 0.0095,
    "Bitcoin": 11881.62,
    # Fixed reference rate: 1 USD = 25,959.0000 VND (no live FX calls).
    # Source: U.S. Department of the Treasury, Treasury Reporting Rates of Exchange (2026-09-30).
    "VND": 1.0 / 25959.0,
}

SUPPORTED_CURRENCIES: tuple[str, ...] = tuple(FX_TO_USD.keys())


def fx_rate_to_usd(currency: str) -> float:
    """Return the fixed USD conversion rate for a whitelisted currency, or raise ValueError."""
    if currency not in FX_TO_USD:
        supported = ", ".join(SUPPORTED_CURRENCIES)
        raise ValueError(
            f"Unsupported currency {currency!r}. Supported currencies: {supported}."
        )
    return FX_TO_USD[currency]


def convert_to_usd(amount: float, currency: str) -> float:
    """Convert an amount in a whitelisted currency to USD using FX_TO_USD."""
    return float(amount) * fx_rate_to_usd(currency)


def fx_case_sql(col: str) -> str:
    """Build a DuckDB SQL CASE expression mapping whitelisted currencies to USD rates.

    Intended for DuckDB SQL only (Spark uses the Column API in pipeline/typologies.py).
    Never falls back to 1.0: unknown currencies evaluate to NULL.
    """
    whens = " ".join(
        f"WHEN '{cur.replace(chr(39), chr(39) * 2)}' THEN {rate!r}"
        for cur, rate in FX_TO_USD.items()
    )
    return f"CASE {col} {whens} ELSE NULL END"


def render_dbt_fx_macro() -> str:
    """Render dbt/macros/fx_to_usd.sql from FX_TO_USD so dbt stays in sync with config."""
    whens = "\n".join(
        f"    WHEN '{cur.replace(chr(39), chr(39) * 2)}' THEN {rate!r}"
        for cur, rate in FX_TO_USD.items()
    )
    return (
        "-- Generated from pipeline/config.py FX_TO_USD. Do not edit by hand.\n"
        "-- Never falls back to 1.0: unknown or NULL currencies evaluate to NULL.\n"
        "{% macro fx_rate_to_usd(col) -%}\n"
        "CASE {{ col }}\n"
        f"{whens}\n"
        "    ELSE NULL\n"
        "END\n"
        "{%- endmacro %}\n"
        "\n"
        "{% test supported_currency(model, column_name) %}\n"
        "SELECT {{ column_name }} AS invalid_currency\n"
        "FROM {{ model }}\n"
        "WHERE {{ column_name }} IS NULL\n"
        "   OR {{ fx_rate_to_usd(column_name) }} IS NULL\n"
        "{% endtest %}\n"
    )


DBT_FX_MACRO_PATH = Path(__file__).resolve().parent.parent / "dbt" / "macros" / "fx_to_usd.sql"


def write_dbt_fx_macro(path: str | os.PathLike[str] | None = None) -> Path:
    """Write dbt/macros/fx_to_usd.sql from FX_TO_USD and return the target path."""
    target = Path(path) if path is not None else DBT_FX_MACRO_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_dbt_fx_macro(), encoding="utf-8")
    return target


def format_currency_validation_error(
    bad_entries: list[tuple[str, str | None, int]],
    context: str,
) -> str:
    """Format a clear error listing invalid/NULL currency values, counts, and allowed codes."""
    ordered = sorted(
        bad_entries,
        key=lambda item: (-int(item[2]), item[0], "" if item[1] is None else str(item[1])),
    )
    details = ", ".join(
        f"{col}={'NULL' if val is None else repr(val)} ({int(cnt)})"
        for col, val, cnt in ordered
    )
    supported = ", ".join(SUPPORTED_CURRENCIES)
    return (
        f"Unsupported or NULL currency value(s) in {context}: {details}. "
        f"Supported currencies: {supported}."
    )


@dataclass
class Config:
    transactions: str
    accounts: str
    patterns: str | None
    out_dir: str = "data/processed"
    # Detection rule (fixed on the 2022-09-05 development day, never tuned on the rest)
    window_hours: int = 24            # max gap between two consecutive steps
    max_window_hours: int = 72        # cycles are searched once at this window, smaller windows are filters
    hub_threshold: int = 1000         # drop accounts with more than this many transactions (in + out)
    # Multi-typology rules (calibrated strictly on dev_day = 2022-09-05)
    fan_out_min_peers: int = 5        # ACH outgoing to >= 5 distinct recipients in a calendar day
    pass_through_min_in: int = 3      # ACH incoming from >= 3 distinct senders AND
    pass_through_min_out: int = 2     # ACH outgoing to >= 2 distinct recipients in a calendar day
    sensitivity_windows: list[int] = field(default_factory=lambda: [6, 12, 24, 48, 72])
    dev_day: str = "2022-09-05"
    # Spark
    shuffle_partitions: int = 16
    driver_memory: str = "8g"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pipeline configuration utilities.")
    parser.add_argument(
        "--write-dbt-macro",
        action="store_true",
        help="Regenerate dbt/macros/fx_to_usd.sql from FX_TO_USD.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output path when using --write-dbt-macro (defaults to dbt/macros/fx_to_usd.sql).",
    )
    args = parser.parse_args(argv)
    if args.write_dbt_macro:
        written = write_dbt_fx_macro(args.output)
        print(f"Wrote {written}")
        return 0
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
